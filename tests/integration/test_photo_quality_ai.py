from __future__ import annotations

from contextlib import contextmanager
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import threading
from uuid import uuid4

from PIL import Image
import pytest

from inktime.app.api import photos as photos_api
from inktime.app.domain.photos import PhotoPreprocessor
from inktime.app.providers.base import ProviderResponse, Usage, VisionProvider
from inktime.app.providers.router import FailoverVisionProvider, ProviderChannel
from inktime.app.services import analysis as analysis_module
from inktime.app.workers.scanner import PhotoScanner
from tests.conftest import create_admin, csrf, login
from tests.integration.test_jobs import add_photos
from tests.unit.test_analysis_schema import valid_result


class CountingProvider(VisionProvider):
    name = "Counting Provider"

    def __init__(self, result=None):
        self.result = result or valid_result()
        self.analyze_calls = 0

    def analyze(self, **_kwargs):
        self.analyze_calls += 1
        return ProviderResponse(json.dumps(self.result, ensure_ascii=False), Usage(100, 20, 0))

    def repair_json(self, **_kwargs):
        raise AssertionError("valid JSON should not need repair")

    def submit_batch(self, requests, completion_window="24h"):
        return "batch"

    def poll_batch(self, batch_id):
        return {"status": "completed"}

    def cancel_batch(self, batch_id):
        return {"status": "cancelled"}

    def estimate_cost(self, model, usage):
        return (usage.input_tokens + usage.output_tokens) / 1_000_000

    def validate_config(self):
        return True, "ok"


class SlowCountingProvider(CountingProvider):
    def analyze(self, **kwargs):
        time.sleep(0.1)
        return super().analyze(**kwargs)


def _scan(app, tmp_path, *, screenshot=False, duplicate=False):
    root = tmp_path / "photos"
    root.mkdir()
    filename = "螢幕快照.png" if screenshot else "photo.jpg"
    Image.effect_noise((900, 600), 90).convert("RGB").save(root / filename)
    if duplicate:
        (root / "copy.jpg").write_bytes((root / filename).read_bytes())
    scanned = PhotoScanner(
        app.extensions["inktime_photo_repository"],
        PhotoPreprocessor(),
        app.extensions["inktime_thumbnail_cache"],
    ).scan("測試照片", root, build_thumbnails=False)
    with app.extensions["inktime_database"].session() as connection:
        return [
            str(row[0])
            for row in connection.execute(
                "SELECT id FROM photos WHERE library_id=? ORDER BY relative_path",
                (scanned["library_id"],),
            )
        ]


def _setting(app, key, value):
    app.extensions["inktime_settings_repository"].update(key, value, changed_by="test", source_ip="127.0.0.1")


def _manual_excluded_photo(app, tmp_path, *, actor: str) -> str:
    photo_id = _scan(app, tmp_path)[0]
    app.extensions["inktime_photo_repository"].set_exclusion(
        photo_id, action="exclude", changed_by=actor
    )
    return photo_id


def _enable_fake_usable_provider(app) -> str:
    """Configure a usable route without making any external Provider request."""

    return app.extensions["inktime_provider_repository"].save(
        {
            "name": "CI fake Vision Provider",
            "kind": "openai_compatible",
            "base_url": "https://provider.invalid/v1",
            "api_key": "test-provider-secret",
            "enabled": True,
        },
        user_id="test",
    )


def test_excluded_photo_is_shown_and_restore_is_selectable(client, app, tmp_path):
    user_id = create_admin(app)
    login(client)
    photo_id = _scan(app, tmp_path, screenshot=True)[0]

    page = client.get("/photos/excluded")
    assert page.status_code == 200
    assert "螢幕快照.png" in page.get_data(as_text=True)

    restored = app.extensions["inktime_photo_repository"].set_exclusion(
        photo_id, action="restore", changed_by=user_id
    )
    assert restored["eligible"] == 1
    assert photo_id in app.extensions["inktime_photo_repository"].eligible_photo_ids()
    assert photo_id not in {
        str(row["id"]) for row in app.extensions["inktime_photo_repository"].search_exclusions()
    }


def test_manual_restore_does_not_immediately_reexclude(app, tmp_path):
    user_id = create_admin(app)
    photo_id = _scan(app, tmp_path, screenshot=True)[0]
    repository = app.extensions["inktime_photo_repository"]
    repository.set_exclusion(photo_id, action="restore", changed_by=user_id)
    unchanged = repository.set_exclusion(photo_id, action="reanalyze", changed_by=user_id)
    assert unchanged["exclusion_status"] == "manually_restored"
    assert unchanged["manual_override"] == 1


def test_background_reanalysis_preserves_automatic_exclusion(app, tmp_path):
    actor = create_admin(app)
    photo_id = _scan(app, tmp_path, screenshot=True)[0]
    repository = app.extensions["inktime_photo_repository"]
    before = repository.get_with_path(photo_id)

    after = repository.set_exclusion(photo_id, action="reanalyze", changed_by=actor)

    assert after["eligible"] == before["eligible"] == 0
    assert after["exclusion_status"] == before["exclusion_status"] == "auto_excluded"
    assert after["reject_reason"] == before["reject_reason"]
    assert after["reject_details_json"] == before["reject_details_json"]


def test_reapply_rules_never_restores_manual_exclusion(app, tmp_path):
    actor = create_admin(app)
    photo_id = _scan(app, tmp_path)[0]
    repository = app.extensions["inktime_photo_repository"]
    repository.set_exclusion(photo_id, action="exclude", changed_by=actor)
    before = repository.get_with_path(photo_id)

    after = repository.set_exclusion(
        photo_id,
        action="reanalyze",
        changed_by=actor,
        reapply_rules=True,
    )

    assert after["eligible"] == 0
    assert after["exclusion_status"] == "manually_excluded"
    assert after["reject_reason"] == before["reject_reason"]


@pytest.mark.parametrize("enabled", [False, True])
def test_reapply_quality_rules_uses_current_settings_snapshot(client, app, tmp_path, enabled):
    create_admin(app)
    login(client)
    photo_id = _scan(app, tmp_path)[0]
    repository = app.extensions["inktime_photo_repository"]
    with repository.database.transaction() as connection:
        connection.execute("UPDATE photos SET blur_score=44.54,contrast=11.8,manual_override=0,favorite=0 WHERE id=?", (photo_id,))
    _setting(app, "analysis.prefilter_low_quality", enabled)
    response = client.post(f"/api/v1/photos/{photo_id}/exclusion", json={"action": "reanalyze", "reapply_rules": True},
                           headers={"X-CSRF-Token": csrf(client)})
    assert response.status_code == 200
    photo = repository.get_with_path(photo_id)
    assert photo["eligible"] == (0 if enabled else 1)
    assert photo["exclusion_status"] == ("auto_excluded" if enabled else "eligible")


def test_missing_photo_limit_settings_default_to_unlimited_without_overwriting_explicit_plan(app, monkeypatch):
    service = app.extensions["inktime_analysis_service"]
    settings = app.extensions["inktime_settings_repository"]
    original_get = settings.get
    limit_keys = {"analysis.ai_daily_photo_limit", "analysis.ai_monthly_photo_limit"}

    def without_limits(key, default=None):
        return default if key in limit_keys else original_get(key, default)

    monkeypatch.setattr(settings, "get", without_limits)
    captured = {}

    def check_limits(**kwargs):
        captured.update(kwargs)
        return False

    monkeypatch.setattr(service.photos, "ai_limit_reached", check_limits)
    assert not service._photo_limits_reached()
    assert captured["daily_limit"] == captured["monthly_limit"] == 0
    assert not service._photo_limits_reached({"daily_photo_limit": 12, "monthly_photo_limit": 34})
    assert captured["daily_limit"] == 12
    assert captured["monthly_limit"] == 34
    plan = service.build_plan(
        strategy="local", provider_route=[], scoring_profile_id=str(app.extensions["inktime_scoring_repository"].current()["id"]),
    )
    assert plan["ai_execution_policy"]["daily_photo_limit"] == 0
    assert plan["ai_execution_policy"]["monthly_photo_limit"] == 0


def test_ai_off_does_not_call_provider(app, tmp_path):
    photo_id = _scan(app, tmp_path)[0]
    _setting(app, "analysis.ai_mode", "off")
    provider = CountingProvider()
    result = app.extensions["inktime_analysis_service"].analyze_photo(
        photo_id=photo_id, job_id=None, provider=provider, strategy="high_quality", high_model="test"
    )
    assert result["stage"] == "local_fallback"
    assert provider.analyze_calls == 0


def test_force_ai_cannot_send_manually_excluded_photo(app, tmp_path):
    actor = create_admin(app)
    photo_id = _manual_excluded_photo(app, tmp_path, actor=actor)
    repository = app.extensions["inktime_photo_repository"]
    before = repository.get_with_path(photo_id)
    _setting(app, "analysis.execution_mode", "local_with_manual_ai")
    provider = CountingProvider()
    result = app.extensions["inktime_analysis_service"].analyze_photo(
        photo_id=photo_id, job_id=None, provider=provider, strategy="single",
        force_ai=True, force_actor=actor, force_recompute=True,
    )
    assert result["stage"] == "prefilter"
    assert provider.analyze_calls == 0
    after = repository.get_with_path(photo_id)
    for key in ("eligible", "exclusion_status", "reject_reason"):
        assert after[key] == before[key]
    with app.extensions["inktime_database"].session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM billable_operations").fetchone()[0] == 0


def test_confirmed_screenshot_cannot_cross_force_ai_send_boundary(app, tmp_path):
    actor = create_admin(app)
    photo_id = _scan(app, tmp_path, screenshot=True)[0]
    _setting(app, "analysis.execution_mode", "local_with_manual_ai")
    provider = CountingProvider()

    result = app.extensions["inktime_analysis_service"].analyze_photo(
        photo_id=photo_id,
        job_id=None,
        provider=provider,
        strategy="high_quality",
        force_ai=True,
        force_actor=actor,
        force_recompute=True,
    )

    assert result["stage"] == "prefilter"
    assert provider.analyze_calls == 0


def test_manual_ai_api_requires_explicit_restore_and_reuses_prior_results(client, app, tmp_path):
    actor = create_admin(app)
    login(client)
    _enable_fake_usable_provider(app)
    excluded_id = _manual_excluded_photo(app, tmp_path, actor=actor)
    _setting(app, "analysis.execution_mode", "local_with_manual_ai")
    headers = {"X-CSRF-Token": csrf(client)}
    rejected = client.post(f"/api/v1/photos/{excluded_id}/ai", headers=headers)
    assert rejected.status_code == 409
    assert "明確恢復" in rejected.json["message"]
    assert client.post(f"/api/v1/photos/{excluded_id}/exclusion", json={"action": "restore"}, headers=headers).status_code == 200
    queued = client.post(f"/api/v1/photos/{excluded_id}/ai", headers=headers)
    assert queued.status_code == 201
    job = app.extensions["inktime_job_repository"].get(queued.json["id"])
    assert json.loads(job["settings_json"])["force_ai"] is True
    assert job["force_recompute"] == 0
    assert job["analysis_fingerprint"]
    assert [item["photo_id"] for item in app.extensions["inktime_job_repository"].list_items(job["id"])] == [excluded_id]


def test_confirmed_screenshot_ai_api_is_controlled_and_creates_no_job(client, app, tmp_path):
    create_admin(app)
    login(client)
    _enable_fake_usable_provider(app)
    photo_id = _scan(app, tmp_path, screenshot=True)[0]
    _setting(app, "analysis.execution_mode", "local_with_manual_ai")
    with app.extensions["inktime_database"].session() as connection:
        before_jobs = int(connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0])

    response = client.post(
        f"/api/v1/photos/{photo_id}/ai", headers={"X-CSRF-Token": csrf(client)}
    )

    assert response.status_code == 409
    assert {key: response.json[key] for key in ("error_code", "message")} == {
        "error_code": "VLM-008",
        "message": "已確認為截圖；為保護隱私與額度，禁止送入 AI 模型",
    }
    assert response.json["user_error"]["title"] == "這張照片不允許傳送給模型"
    with app.extensions["inktime_database"].session() as connection:
        assert int(connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]) == before_jobs


def test_manual_ai_idempotency_key_is_namespaced_per_endpoint(client, app, tmp_path):
    actor = create_admin(app)
    login(client)
    _enable_fake_usable_provider(app)
    single_root = tmp_path / "single"
    batch_root = tmp_path / "batch"
    single_root.mkdir()
    batch_root.mkdir()
    excluded_id = _manual_excluded_photo(app, single_root, actor=actor)
    batch_id = _manual_excluded_photo(app, batch_root, actor=actor)
    for photo_id in [excluded_id, batch_id]:
        app.extensions["inktime_photo_repository"].set_exclusion(photo_id, action="restore", changed_by=actor)
    _setting(app, "analysis.ai_mode", "off")
    _setting(app, "analysis.execution_mode", "local_with_manual_ai")
    headers = {"X-CSRF-Token": csrf(client), "Idempotency-Key": "shared-manual-key"}

    single = client.post(f"/api/v1/photos/{excluded_id}/ai", headers=headers)
    batch = client.post(
        "/api/v1/photos/exclusions/ai",
        json={"photo_ids": [batch_id]},
        headers=headers,
    )

    assert single.status_code == 201
    assert batch.status_code == 201
    assert single.json["id"] != batch.json["id"]


def test_manual_ai_idempotency_conflict_has_stable_api_error_code(client, app, tmp_path):
    actor = create_admin(app)
    login(client)
    _enable_fake_usable_provider(app)
    first_root = tmp_path / "first-excluded"
    second_root = tmp_path / "second-excluded"
    first_root.mkdir()
    second_root.mkdir()
    excluded_ids = [
        _manual_excluded_photo(app, first_root, actor=actor),
        _manual_excluded_photo(app, second_root, actor=actor),
    ]
    assert excluded_ids[0] != excluded_ids[1]
    for photo_id in [*excluded_ids]:
        app.extensions["inktime_photo_repository"].set_exclusion(photo_id, action="restore", changed_by=actor)
    _setting(app, "analysis.ai_mode", "off")
    _setting(app, "analysis.execution_mode", "local_with_manual_ai")
    headers = {"X-CSRF-Token": csrf(client), "Idempotency-Key": "manual-conflict-key"}

    first = client.post(f"/api/v1/photos/{excluded_ids[0]}/ai", headers=headers)
    second = client.post(f"/api/v1/photos/{excluded_ids[1]}/ai", headers=headers)

    assert first.status_code == 201
    assert second.status_code == 409
    assert second.json["error_code"] == "IDEMPOTENCY_CONFLICT"


def test_single_excluded_photo_ai_without_provider_is_controlled_and_side_effect_free(
    client, app, tmp_path
):
    actor = create_admin(app)
    login(client)
    excluded_id = _manual_excluded_photo(app, tmp_path, actor=actor)
    for photo_id in [excluded_id]:
        app.extensions["inktime_photo_repository"].set_exclusion(photo_id, action="restore", changed_by=actor)
    _setting(app, "analysis.ai_mode", "off")
    _setting(app, "analysis.execution_mode", "local_with_manual_ai")
    with app.extensions["inktime_database"].session() as connection:
        before_jobs = int(connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0])

    response = client.post(
        f"/api/v1/photos/{excluded_id}/ai", headers={"X-CSRF-Token": csrf(client)}
    )
    batch_response = client.post(
        "/api/v1/photos/exclusions/ai",
        json={"photo_ids": [excluded_id]},
        headers={"X-CSRF-Token": csrf(client)},
    )
    _setting(app, "analysis.execution_mode", "automatic_ai")
    _setting(app, "analysis.ai_mode", "top_candidates")
    automatic_response = client.post(
        "/api/v1/photos/ai/run",
        json={},
        headers={"X-CSRF-Token": csrf(client)},
    )

    for rejected in (response, batch_response, automatic_response):
        assert rejected.status_code == 409
        assert {key: rejected.json[key] for key in ("error_code", "message")} == {
            "error_code": "VLM-008",
            "message": "目前沒有已啟用且設定完整的 Vision Provider",
        }
        assert "模型設定" in rejected.json["user_error"]["title"]
    with app.extensions["inktime_database"].session() as connection:
        assert int(connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]) == before_jobs


def test_ai_cache_hit_does_not_call_provider_twice(app, tmp_path, monkeypatch):
    first_id = _scan(app, tmp_path)[0]
    _setting(app, "analysis.ai_mode", "eligible")
    first = CountingProvider()
    service = app.extensions["inktime_analysis_service"]
    service.analyze_photo(
        photo_id=first_id, job_id=None, provider=first, strategy="high_quality", high_model="test"
    )
    second = CountingProvider()
    cache = app.extensions["inktime_thumbnail_cache"]
    calls = 0
    original = cache.acquire_for_use

    @contextmanager
    def counted_thumbnail(*args, **kwargs):
        nonlocal calls
        calls += 1
        with original(*args, **kwargs) as path:
            yield path

    monkeypatch.setattr(cache, "acquire_for_use", counted_thumbnail)
    cached = service.analyze_photo(
        photo_id=first_id, job_id=None, provider=second, strategy="high_quality", high_model="test"
    )
    assert cached["stage"] == "cache"
    assert second.analyze_calls == 0
    assert calls == 0


def test_circuit_open_provider_cache_is_used_before_failover(app, tmp_path):
    photo_id = _scan(app, tmp_path)[0]
    _setting(app, "analysis.ai_mode", "eligible")
    _setting(app, "analysis.prefilter_enabled", False)
    service = app.extensions["inktime_analysis_service"]
    first = CountingProvider()
    first.provider_id = "provider-a"
    fallback = CountingProvider()
    fallback.provider_id = "provider-b"
    service.analyze_photo(
        photo_id=photo_id,
        job_id=None,
        provider=first,
        strategy="high_quality",
        high_model="route-cache",
    )
    channel = ProviderChannel(first, priority=1, max_concurrency=1)
    channel.circuit_until = time.monotonic() + 60
    router = FailoverVisionProvider([channel, ProviderChannel(fallback, priority=2)])

    result = service.analyze_photo(
        photo_id=photo_id,
        job_id=None,
        provider=router,
        strategy="high_quality",
        high_model="route-cache",
    )

    assert result["stage"] == "cache"
    assert first.analyze_calls == 1
    assert fallback.analyze_calls == 0
    assert not channel.request_times
    assert channel.semaphore.acquire(blocking=False) is True
    channel.semaphore.release()


def test_rate_limited_provider_cache_is_used_without_a_network_permit(app, tmp_path):
    photo_id = _scan(app, tmp_path)[0]
    _setting(app, "analysis.ai_mode", "eligible")
    _setting(app, "analysis.prefilter_enabled", False)
    service = app.extensions["inktime_analysis_service"]
    first = CountingProvider()
    first.provider_id = "provider-a"
    fallback = CountingProvider()
    fallback.provider_id = "provider-b"
    service.analyze_photo(
        photo_id=photo_id,
        job_id=None,
        provider=first,
        strategy="high_quality",
        high_model="rate-cache",
    )
    channel = ProviderChannel(first, priority=1, max_concurrency=1, requests_per_minute=1)
    channel.request_times.append(time.monotonic())
    router = FailoverVisionProvider([channel, ProviderChannel(fallback, priority=2)])

    result = service.analyze_photo(
        photo_id=photo_id,
        job_id=None,
        provider=router,
        strategy="high_quality",
        high_model="rate-cache",
    )

    assert result["stage"] == "cache"
    assert first.analyze_calls == 1
    assert fallback.analyze_calls == 0
    assert len(channel.request_times) == 1
    assert channel.semaphore.acquire(blocking=False) is True
    channel.semaphore.release()


def test_token_limited_provider_cache_is_used_without_failover(app, tmp_path):
    photo_id = _scan(app, tmp_path)[0]
    _setting(app, "analysis.ai_mode", "eligible")
    _setting(app, "analysis.prefilter_enabled", False)
    service = app.extensions["inktime_analysis_service"]
    first = CountingProvider()
    first.provider_id = "provider-a"
    fallback = CountingProvider()
    fallback.provider_id = "provider-b"
    service.analyze_photo(
        photo_id=photo_id,
        job_id=None,
        provider=first,
        strategy="high_quality",
        high_model="token-cache",
    )
    channel = ProviderChannel(first, priority=1, max_concurrency=1, tokens_per_minute=1)
    channel.token_events.append((time.monotonic(), 1))
    router = FailoverVisionProvider([channel, ProviderChannel(fallback, priority=2)])

    result = service.analyze_photo(
        photo_id=photo_id,
        job_id=None,
        provider=router,
        strategy="high_quality",
        high_model="token-cache",
    )

    assert result["stage"] == "cache"
    assert first.analyze_calls == 1
    assert fallback.analyze_calls == 0
    assert len(channel.token_events) == 1
    assert channel.semaphore.acquire(blocking=False) is True
    channel.semaphore.release()


@pytest.mark.parametrize("first_unavailable", [False, True])
def test_failover_reuses_saved_caption_even_if_primary_recovers(app, tmp_path, first_unavailable):
    photo_id = _scan(app, tmp_path)[0]
    _setting(app, "analysis.ai_mode", "eligible")
    _setting(app, "analysis.prefilter_enabled", False)
    service = app.extensions["inktime_analysis_service"]
    first = CountingProvider()
    first.provider_id = "provider-a"
    fallback = CountingProvider()
    fallback.provider_id = "provider-b"
    original = service.analyze_photo(
        photo_id=photo_id,
        job_id=None,
        provider=fallback,
        strategy="high_quality",
        high_model="failover-cache",
    )
    channel = ProviderChannel(first, priority=1)
    if first_unavailable:
        channel.circuit_until = time.monotonic() + 60
    router = FailoverVisionProvider([channel, ProviderChannel(fallback, priority=2)])

    result = service.analyze_photo(
        photo_id=photo_id,
        job_id=None,
        provider=router,
        strategy="high_quality",
        high_model="failover-cache",
    )

    assert result["stage"] == "cache"
    assert result["analysis"]["side_caption"] == original["analysis"]["side_caption"]
    assert result["_actual_cost"] == 0
    assert first.analyze_calls == 0
    assert fallback.analyze_calls == 1


def test_network_unavailable_provider_fails_over_after_cache_miss(app, tmp_path):
    photo_id = _scan(app, tmp_path)[0]
    _setting(app, "analysis.ai_mode", "eligible")
    _setting(app, "analysis.prefilter_enabled", False)
    service = app.extensions["inktime_analysis_service"]
    first = CountingProvider()
    first.provider_id = "provider-a"
    fallback = CountingProvider()
    fallback.provider_id = "provider-b"
    channel = ProviderChannel(first, priority=1, requests_per_minute=1)
    channel.request_times.append(time.monotonic())
    router = FailoverVisionProvider([channel, ProviderChannel(fallback, priority=2)])

    result = service.analyze_photo(
        photo_id=photo_id,
        job_id=None,
        provider=router,
        strategy="high_quality",
        high_model="network-failover",
    )

    assert result["stage"] == "single"
    assert first.analyze_calls == 0
    assert fallback.analyze_calls == 1
    with app.extensions["inktime_database"].session() as connection:
        reserved = connection.execute(
            "SELECT count(*) FROM ai_cache_reservations WHERE status='reserved'"
        ).fetchone()[0]
    assert reserved == 0


def test_concurrent_requests_share_one_provider_call_and_thumbnail(app, tmp_path, monkeypatch):
    photo_id = _scan(app, tmp_path)[0]
    _setting(app, "analysis.ai_mode", "eligible")
    _setting(app, "analysis.prefilter_enabled", False)
    service = app.extensions["inktime_analysis_service"]
    provider = SlowCountingProvider()
    cache = app.extensions["inktime_thumbnail_cache"]
    calls = 0
    original = cache.acquire_for_use

    @contextmanager
    def counted_thumbnail(*args, **kwargs):
        nonlocal calls
        calls += 1
        with original(*args, **kwargs) as path:
            yield path

    monkeypatch.setattr(cache, "acquire_for_use", counted_thumbnail)
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(
                lambda _ignored: service.analyze_photo(
                    photo_id=photo_id,
                    job_id=None,
                    provider=provider,
                    strategy="high_quality",
                    high_model="concurrent",
                ),
                range(2),
            )
        )
    assert provider.analyze_calls == 1
    assert calls == 1
    assert {result["stage"] for result in results} == {"single", "cache"}


def test_paid_result_is_recovered_without_network_or_new_job_cost_after_cache_loss(app, tmp_path):
    photo_id = _scan(app, tmp_path)[0]
    _setting(app, "analysis.ai_mode", "eligible")
    _setting(app, "analysis.prefilter_enabled", False)
    provider = CountingProvider()
    service = app.extensions["inktime_analysis_service"]
    arguments = dict(photo_id=photo_id, job_id=None, provider=provider, strategy="single", high_model="test")
    first = service.analyze_photo(**arguments)
    assert first["_actual_cost"] > 0
    database = app.extensions["inktime_database"]
    with database.transaction() as connection:
        connection.execute("DELETE FROM photo_analysis WHERE photo_id=?", (photo_id,))
        connection.execute("DELETE FROM ai_analysis_cache")
    recovered = service.analyze_photo(**arguments)
    assert recovered["stage"] == "cache"
    assert recovered["_actual_cost"] == 0
    assert recovered["analysis"] == first["analysis"]
    assert provider.analyze_calls == 1
    with database.session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM billable_operations").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM api_usage").fetchone()[0] == 1


@pytest.mark.parametrize("mode", ["chat", "responses", "seasonal", "legacy-approved"])
def test_saved_transport_reply_recovers_after_interruption_with_provider_offline(app, client, tmp_path, monkeypatch, mode):
    from inktime.app.providers.openai_compatible import ProviderHTTPError
    from inktime.app.repositories.billable_operations import BillableOperationRepository
    from inktime.app.repositories.model_evidence import save_model_request, save_model_transport_response

    photo_id = _scan(app, tmp_path)[0]
    _setting(app, "analysis.ai_mode", "eligible")
    _setting(app, "analysis.prefilter_enabled", False)
    database = app.extensions["inktime_database"]
    source = tmp_path / "photos" / "photo.jpg"
    original_bytes = source.read_bytes()
    original_mtime = source.stat().st_mtime_ns
    original_caption = "那天的風和笑容都在。"

    class InterruptedProvider(CountingProvider):
        def analyze(self, **_kwargs):
            self.analyze_calls += 1
            with database.session() as connection:
                operation_id = connection.execute(
                    "SELECT id FROM billable_operations WHERE state='started'"
                ).fetchone()[0]
            content = json.dumps(valid_result(side_caption=original_caption), ensure_ascii=False)
            if mode == "responses":
                body = {"status": "completed", "output": [
                    {"type": "message", "content": [{"type": "output_text", "text": content}]},
                ]}
                request = {"model": "old-model", "input": []}
            else:
                body = {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}
                request = {"model": "old-model", "messages": []}
            body.update(id="fixture-body-id", model="served-fixture",
                        usage={"input_tokens": 100, "output_tokens": 20, "cost": 0.002})
            save_model_request(database, operation_id, request)
            save_model_transport_response(
                database, operation_id, json.dumps(body, ensure_ascii=False),
                http_status=200, request_id="fixture-header-id",
            )
            raise ProviderHTTPError("fixture interrupted after durable receipt", "VLM-001",
                                    ambiguous=True, vision_started=True, request_started=True)

    provider = InterruptedProvider()
    service = app.extensions["inktime_analysis_service"]
    arguments = dict(photo_id=photo_id, job_id=None, strategy="single")
    with pytest.raises(ProviderHTTPError):
        service.analyze_photo(**arguments, provider=provider, high_model="old-model")
    with database.session() as connection:
        assert connection.execute("SELECT state FROM billable_operations").fetchone()[0] == "started"
        assert connection.execute("SELECT status FROM api_usage").fetchone()[0] == "failed"
        operation_id, sha = connection.execute("SELECT id,content_sha256 FROM billable_operations").fetchone()

    with pytest.raises(ValueError, match="已有可用"):
        BillableOperationRepository(database).approve_resend(operation_id, reason="fixture approval")

    restarted = analysis_module.PhotoAnalysisService(
        service.photos, service.usage, service.thumbnails, budgets=service.budgets, settings=service.settings,
    )
    if mode == "responses":
        from inktime.app.workers.runner import WorkerRunner

        create_admin(app)
        login(client)
        _setting(app, "analysis.execution_mode", "local_with_manual_ai")
        queued = client.post(f"/api/v1/photos/{photo_id}/ai", headers={"X-CSRF-Token": csrf(client)})
        assert queued.status_code == 201
        job_id = queued.json["id"]
        app.extensions["inktime_job_service"].start(job_id)
        assert WorkerRunner(app).run_once() == 1
        item = app.extensions["inktime_job_repository"].list_items(job_id)[0]
        assert item["status"] == "completed"
        assert json.loads(item["result_json"])["analysis"]["side_caption"] == original_caption
    elif mode == "seasonal":
        from inktime.app.workers.runner import WorkerRunner

        _setting(app, "analysis.execution_mode", "seasonal_ai")
        seasonal = app.extensions["inktime_seasonal_analysis_service"]
        target = seasonal.today().isoformat()
        with database.transaction() as connection:
            task_id = connection.execute(
                """INSERT INTO seasonal_analysis_tasks(
                    content_sha256,photo_id,status,target_date,created_at,updated_at
                ) VALUES (?,?,'unknown',?,?,?)""",
                (sha, photo_id, target, target, target),
            ).lastrowid

        def no_router(*args, **kwargs):
            raise AssertionError("seasonal recovery must not build a model route")

        monkeypatch.setattr(seasonal.providers, "build_router", no_router)
        create_admin(app)
        login(client)
        page = client.get("/analysis/seasonal")
        assert page.status_code == 200
        assert "恢復已保存回應" in page.get_data(as_text=True)
        queued = client.post(f"/api/v1/analysis/seasonal/tasks/{task_id}/retry",
                             json={}, headers={"X-CSRF-Token": csrf(client)})
        assert queued.status_code == 201
        assert WorkerRunner(app).run_once() == 1
        item = app.extensions["inktime_job_repository"].list_items(queued.json["id"])[0]
        assert item["status"] == "completed"
        assert json.loads(item["result_json"])["analysis"]["side_caption"] == original_caption
    elif mode == "legacy-approved":
        with database.transaction() as connection:
            connection.execute(
                "UPDATE billable_operations SET state='approved',resolution_note=resolution_note||char(10)||'old approval'"
            )
    for _ in range(2):
        restored = restarted.analyze_photo(**arguments, provider=None, high_model="future-model")
        assert restored["analysis"]["side_caption"] == original_caption
        assert restored["_actual_cost"] == 0
    assert provider.analyze_calls == 1
    with database.session() as connection:
        assert connection.execute("SELECT state FROM billable_operations").fetchone()[0] == "completed"
        assert connection.execute("SELECT COUNT(*) FROM billable_operations").fetchone()[0] == 1
        usage = connection.execute("SELECT status,actual_cost,request_id,model FROM api_usage").fetchall()
        assert [tuple(row) for row in usage] == [("completed", 0.002, "fixture-header-id", "served-fixture")]
    assert source.read_bytes() == original_bytes
    assert source.stat().st_mtime_ns == original_mtime


def test_queued_manual_analysis_and_caption_are_bound_to_the_original_bytes(app, client, tmp_path, monkeypatch):
    from inktime.app.workers.runner import WorkerRunner

    photo_id = _scan(app, tmp_path)[0]
    _setting(app, "analysis.execution_mode", "local_with_manual_ai")
    fake = CountingProvider()
    providers = app.extensions["inktime_provider_service"]
    monkeypatch.setattr(providers, "usable_route_snapshot", lambda: [{"provider_id": "fake", "model": "fake"}])
    monkeypatch.setattr(providers, "build_router", lambda *args, **kwargs: fake)
    repository = app.extensions["inktime_photo_repository"]
    old_sha = repository.get_with_path(photo_id)["sha256"]
    with repository.database.transaction() as connection:
        connection.execute(
            "INSERT INTO photo_reviews(photo_id,caption_override,version,updated_at) VALUES (?,?,3,'2026-01-01')",
            (photo_id, "舊照片的人工一句話"),
        )
    create_admin(app)
    login(client)
    queued = client.post(f"/api/v1/photos/{photo_id}/ai", headers={"X-CSRF-Token": csrf(client)})
    assert queued.status_code == 201
    job_id = queued.json["id"]
    job_repository = app.extensions["inktime_job_repository"]
    assert job_repository.list_items(job_id)[0]["analysis_content_sha256"] == old_sha

    source = tmp_path / "photos" / "photo.jpg"
    Image.new("RGB", (900, 600), "blue").save(source)
    scanner = PhotoScanner(repository, PhotoPreprocessor(), app.extensions["inktime_thumbnail_cache"])
    original = repository.get_with_path(photo_id)
    with repository.database.session() as connection:
        library_name = connection.execute("SELECT name FROM libraries WHERE id=?", (original["library_id"],)).fetchone()[0]
    scanner.scan(library_name, source.parent, mode="full", build_thumbnails=False)
    assert repository.get_with_path(photo_id)["sha256"] != old_sha
    assert app.extensions["inktime_render_service"]._photo_level_caption_override(photo_id) is None
    with repository.database.session() as connection:
        archived = connection.execute(
            "SELECT photo_json FROM photo_content_history WHERE photo_id=? AND content_sha256=?",
            (photo_id, old_sha),
        ).fetchone()
        assert json.loads(archived[0])["reviews"][0]["caption_override"] == "舊照片的人工一句話"
        review = connection.execute("SELECT version FROM photo_reviews WHERE photo_id=?", (photo_id,)).fetchone()
        assert review[0] == 4
    app.extensions["inktime_job_service"].start(job_id)
    assert WorkerRunner(app).run_once() == 1
    assert job_repository.list_items(job_id)[0]["error_code"] == "CONFIG_INVALID"
    assert fake.analyze_calls == 0


def test_source_replacement_with_same_size_and_mtime_cannot_reuse_old_analysis(app, tmp_path):
    import os
    from inktime.app.domain.photos.formats import ImageSourceError

    photo_id = _scan(app, tmp_path)[0]
    _setting(app, "analysis.ai_mode", "eligible")
    _setting(app, "analysis.prefilter_enabled", False)
    provider = CountingProvider()
    service = app.extensions["inktime_analysis_service"]
    arguments = dict(photo_id=photo_id, job_id=None, provider=provider, strategy="single", high_model="test")
    service.analyze_photo(**arguments)
    source = tmp_path / "photos" / "photo.jpg"
    original = source.stat()
    payload = bytearray(source.read_bytes())
    payload[10] ^= 1
    source.write_bytes(payload)
    os.utime(source, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert source.stat().st_size == original.st_size
    with pytest.raises(ImageSourceError) as error:
        service.analyze_photo(**arguments)
    assert error.value.code == "THUMB-004"
    assert provider.analyze_calls == 1


def test_retry_of_same_confirmed_recompute_job_reuses_its_result(app, tmp_path):
    photo_id = _scan(app, tmp_path)[0]
    _setting(app, "analysis.ai_mode", "eligible")
    _setting(app, "analysis.prefilter_enabled", False)
    actor = create_admin(app)
    service = app.extensions["inktime_analysis_service"]
    jobs = app.extensions["inktime_job_service"]
    job_id = jobs.create_analysis_job(
        name="explicit fixture recompute", strategy="single", settings={}, created_by=actor,
        photo_ids=[photo_id], force_recompute=True, budget_limit=None,
    )
    provider = CountingProvider()
    arguments = dict(photo_id=photo_id, job_id=job_id, strategy="single", provider=provider, force_recompute=True)
    first = service.analyze_photo(**arguments)
    replayed = service.analyze_photo(**arguments)
    assert first["_actual_cost"] > 0
    assert replayed["_actual_cost"] == 0
    assert replayed["analysis"]["side_caption"] == first["analysis"]["side_caption"]
    assert provider.analyze_calls == 1


def test_concurrent_jobs_using_different_models_only_send_each_content_once(app, tmp_path):
    photo_id = _scan(app, tmp_path)[0]
    _setting(app, "analysis.ai_mode", "eligible")
    _setting(app, "analysis.prefilter_enabled", False)
    service = app.extensions["inktime_analysis_service"]
    first = SlowCountingProvider(valid_result(side_caption="保留第一句測試短句。"))
    first.provider_id = "fixture-first"
    second = SlowCountingProvider(valid_result(side_caption="保留第二句測試短句。"))
    second.provider_id = "fixture-second"
    with ThreadPoolExecutor(max_workers=2) as executor:
        tasks = [executor.submit(
            service.analyze_photo, photo_id=photo_id, job_id=None, strategy="single",
            provider=provider, high_model=provider.provider_id,
        ) for provider in (first, second)]
        results = [task.result(timeout=30) for task in tasks]
    assert first.analyze_calls + second.analyze_calls == 1
    assert results[0]["analysis"]["side_caption"] == results[1]["analysis"]["side_caption"]
    assert sum(result["_actual_cost"] > 0 for result in results) == 1
    with app.extensions["inktime_database"].session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM api_usage").fetchone()[0] == 1


def test_concurrent_force_requests_share_one_fresh_generation(app, tmp_path):
    actor = create_admin(app)
    photo_id = _scan(app, tmp_path)[0]
    _setting(app, "analysis.ai_mode", "eligible")
    _setting(app, "analysis.prefilter_enabled", False)
    service = app.extensions["inktime_analysis_service"]
    initial = CountingProvider(valid_result(memory_score=31))
    service.analyze_photo(
        photo_id=photo_id, job_id=None, provider=initial, strategy="high_quality", high_model="force"
    )
    force = SlowCountingProvider(valid_result(memory_score=77))
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(
                lambda _ignored: service.analyze_photo(
                    photo_id=photo_id,
                    job_id=None,
                    provider=force,
                    strategy="high_quality",
                    high_model="force",
                    force_ai=True,
                    force_actor=actor,
                    force_recompute=True,
                ),
                range(2),
            )
        )
    assert initial.analyze_calls == 1
    assert force.analyze_calls == 1
    assert {result["analysis"]["memory_score"] for result in results} == {77}


def test_cache_wait_deadline_covers_one_vision_request(app, tmp_path, monkeypatch):
    photo_id = _scan(app, tmp_path)[0]
    photos = app.extensions["inktime_photo_repository"]
    photo = photos.get_with_path(photo_id)
    assert photo is not None
    service = app.extensions["inktime_analysis_service"]
    provider = CountingProvider()
    leases: list[int] = []
    acquisitions = iter([False])
    cached = {
        "result": valid_result(),
        "raw_json": json.dumps(valid_result(), ensure_ascii=False),
        "created_at": "fresh-owner-result",
    }
    cache_reads = 0

    def acquire(_key, _owner, *, lease_seconds=480):
        leases.append(lease_seconds)
        return next(acquisitions, False)

    def get_cache(**_kwargs):
        nonlocal cache_reads
        cache_reads += 1
        # Full-analysis cache lookup accepts a current-schema row, a newly
        # written v2 row carrying the canonical fingerprint, and the
        # historical v2 fingerprint.
        return None if cache_reads <= 3 else cached

    clock = iter([0.0, 121.0])
    monkeypatch.setattr(photos, "acquire_ai_cache_reservation", acquire)
    monkeypatch.setattr(photos, "get_ai_cache", get_cache)
    monkeypatch.setattr(analysis_module.time, "monotonic", lambda: next(clock, 121.0))
    monkeypatch.setattr(analysis_module.time, "sleep", lambda _seconds: None)

    result = service._model_call(
        provider=provider,
        image_factory=lambda: (_ for _ in ()).throw(AssertionError("waiter must reuse owner cache")),
        model="wait-deadline",
        detail="high",
        stage="single_high",
        job_id=None,
        photo_id=photo_id,
        content_sha256=str(photo["sha256"]),
        schema_kind="full",
        caption_controls=None,
        prompt_version="test",
        vision_input={"mode": "test"},
    )
    assert result[3] is True
    assert provider.analyze_calls == 0
    assert leases and set(leases) == {252}


def test_full_v6_json_uses_semantic_ranking_independent_of_gps(app, tmp_path):
    photo_id = _scan(app, tmp_path)[0]
    _setting(app, "analysis.ai_mode", "eligible")
    with app.extensions["inktime_database"].session() as connection:
        connection.execute("UPDATE photos SET gps_lat=22.6273,gps_lon=120.3014 WHERE id=?", (photo_id,))
    result = valid_result(special_level=0)
    provider = CountingProvider(result)
    analyzed = app.extensions["inktime_analysis_service"].analyze_photo(
        photo_id=photo_id, job_id=None, provider=provider, strategy="high_quality", high_model="travel"
    )
    assert analyzed["analysis"]["memory_score"] == result["memory_score"]
    assert provider.analyze_calls == 1
    with app.extensions["inktime_database"].session() as connection:
        row = connection.execute(
            "SELECT memory_score,travel_bonus,base_ranking_score,final_ranking_score FROM photo_analysis WHERE photo_id=?",
            (photo_id,),
        ).fetchone()
    assert row["memory_score"] == result["memory_score"]
    assert row["travel_bonus"] == 0
    assert row["final_ranking_score"] == row["base_ranking_score"]


def test_full_library_splits_large_year_without_omitting_any_photo(app):
    photo_ids = add_photos(app, 1201)
    batches = app.extensions["inktime_photo_repository"].eligible_photo_batches(group_by="year", limit=1201)
    assert [len(ids) for _, ids in batches] == [500, 500, 201]
    assert len({group for group, _ in batches}) == 3
    assert {photo for _, ids in batches for photo in ids} == set(photo_ids)


def _full_library_preview(app, client, group_by):
    with app.extensions["inktime_database"].transaction() as connection:
        connection.execute("UPDATE photos SET sha256=lower(hex(randomblob(32))) WHERE sha256 IS NULL")
    result = client.post("/api/v1/photos/ai/run", json={"batch_by": group_by},
                         headers={"X-CSRF-Token": csrf(client)})
    assert result.status_code == 409 and result.json["confirmation_required"]
    return result.json


def test_full_library_confirmation_and_queue_count_only_active_eligible_photos(client, app):
    create_admin(app)
    login(client)
    _enable_fake_usable_provider(app)
    now = datetime.now(timezone.utc).isoformat()
    library_id = str(uuid4())
    eligible_ids = [str(uuid4()) for _ in range(3)]
    excluded_id = str(uuid4())
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            "INSERT INTO libraries(id,name,root_path,created_at,updated_at) VALUES (?,?,?,?,?)",
            (library_id, "完整選片", "/photos", now, now),
        )
        connection.executemany(
            """
            INSERT INTO photos(id,library_id,relative_path,status,eligible,lifecycle_status,
                               local_candidate_score,created_at,updated_at)
            VALUES (?,?,?,'preprocessed',?,'active',?,?,?)
            """,
            [
                (photo_id, library_id, f"{index}.jpg", 1, float(10 - index), now, now)
                for index, photo_id in enumerate(eligible_ids)
            ]
            + [(excluded_id, library_id, "excluded.jpg", 0, 99.0, now, now)],
        )
    _setting(app, "analysis.ai_mode", "full_library")
    _setting(app, "analysis.ai_daily_photo_limit", 2)
    headers = {"X-CSRF-Token": csrf(client)}
    confirmation = _full_library_preview(app, client, "year")
    signature = confirmation["confirmation_id"]
    assert confirmation["photos"] == 2
    assert confirmation["eligible_total"] == 3

    queued = client.post("/api/v1/photos/ai/run", json={"confirm": True, "confirmation_id": signature, "batch_by": "year"}, headers=headers)
    assert queued.status_code == 201
    assert queued.json["queued"] == 2
    with app.extensions["inktime_database"].session() as connection:
        photo_ids = {
            str(row["photo_id"])
            for row in connection.execute("SELECT photo_id FROM job_items WHERE photo_id IS NOT NULL")
        }
        job_settings = [
            json.loads(str(row["settings_json"]))
            for row in connection.execute("SELECT settings_json FROM jobs WHERE kind='analysis'")
        ]
    assert photo_ids <= set(eligible_ids)
    assert excluded_id not in photo_ids
    assert job_settings and all(settings == {"force_ai": False, "source": "ai-mode"} for settings in job_settings)


def test_manual_vision_job_marks_every_selected_item_for_provider_call(client, app):
    create_admin(app)
    login(client)
    _enable_fake_usable_provider(app)
    _setting(app, "analysis.execution_mode", "automatic_ai")
    photo_ids = add_photos(app, 3)

    response = client.post(
        "/api/v1/jobs",
        json={"name": "手動完整 Vision", "strategy": "single", "photo_ids": photo_ids},
        headers={"X-CSRF-Token": csrf(client)},
    )

    assert response.status_code == 201, response.json
    with app.extensions["inktime_database"].session() as connection:
        row = connection.execute(
            "SELECT settings_json FROM jobs WHERE id=?", (response.json["id"],)
        ).fetchone()
    assert json.loads(str(row["settings_json"])) == {
        "force_ai": True,
        "source": "manual-job",
    }


def test_full_library_group_idempotency_is_bounded_replayable_and_conflict_safe(client, app, monkeypatch):
    create_admin(app)
    login(client)
    _enable_fake_usable_provider(app)
    now = datetime.now(timezone.utc).isoformat()
    library_id = str(uuid4())
    initial_ids = [str(uuid4()), str(uuid4())]
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            "INSERT INTO libraries(id,name,root_path,created_at,updated_at) VALUES (?,?,?,?,?)",
            (library_id, "分組冪等測試", "/photos", now, now),
        )
        connection.executemany(
            """
            INSERT INTO photos(id,library_id,relative_path,status,eligible,lifecycle_status,
                               local_candidate_score,created_at,updated_at)
            VALUES (?,?,?,'preprocessed',1,'active',?,?,?)
            """,
            [
                (initial_ids[0], library_id, "group-a/first.jpg", 10.0, now, now),
                (initial_ids[1], library_id, "group-b/second.jpg", 9.0, now, now),
            ],
        )
    _setting(app, "analysis.ai_mode", "full_library")
    _setting(app, "analysis.ai_daily_photo_limit", 10)
    client_key = "K" * 128
    headers = {
        "X-CSRF-Token": csrf(client),
        "Idempotency-Key": client_key,
    }
    signature = _full_library_preview(app, client, "folder")["confirmation_id"]
    reservation_events = []
    job_repository = app.extensions["inktime_job_repository"]
    photo_repository = app.extensions["inktime_photo_repository"]
    original_reserve = job_repository.reserve_idempotent_request
    original_enumerate = photo_repository.eligible_photo_batches

    def tracked_reserve(*args, **kwargs):
        reservation_events.append("reserve")
        return original_reserve(*args, **kwargs)

    def tracked_enumerate(*args, **kwargs):
        reservation_events.append("enumerate")
        return original_enumerate(*args, **kwargs)

    monkeypatch.setattr(job_repository, "reserve_idempotent_request", tracked_reserve)
    monkeypatch.setattr(photo_repository, "eligible_photo_batches", tracked_enumerate)

    first = client.post(
        "/api/v1/photos/ai/run",
        json={"confirm": True, "confirmation_id": signature, "batch_by": "folder"},
        headers=headers,
    )
    assert first.status_code == 201
    assert reservation_events[:2] == ["reserve", "enumerate"]
    first_job_ids = [job["id"] for job in first.json["jobs"]]
    assert len(first_job_ids) == 2
    with app.extensions["inktime_database"].session() as connection:
        first_rows = connection.execute(
            "SELECT id,dedupe_key FROM jobs WHERE kind='analysis' ORDER BY created_at,id"
        ).fetchall()
    assert [str(row["id"]) for row in first_rows] == first_job_ids
    assert len({str(row["dedupe_key"]) for row in first_rows}) == 2

    replay = client.post(
        "/api/v1/photos/ai/run",
        json={"confirm": True, "confirmation_id": signature, "batch_by": "folder"},
        headers={**headers, "Idempotency-Key": f"  {client_key}  "},
    )
    assert replay.status_code == 201
    assert [job["id"] for job in replay.json["jobs"]] == first_job_ids

    long_key_replay = client.post(
        "/api/v1/photos/ai/run",
        json={"confirm": True, "confirmation_id": signature, "batch_by": "folder"},
        headers={**headers, "Idempotency-Key": f"{client_key}tail"},
    )
    assert long_key_replay.status_code == 201
    assert [job["id"] for job in long_key_replay.json["jobs"]] == first_job_ids

    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            """
            INSERT INTO photos(id,library_id,relative_path,status,eligible,lifecycle_status,
                               local_candidate_score,created_at,updated_at)
            VALUES (?,?,?,'preprocessed',1,'active',?,?,?)
            """,
            (str(uuid4()), library_id, "group-a/new.jpg", 8.0, now, now),
        )
        before_conflict_count = connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]

    same_request_after_library_change = client.post(
        "/api/v1/photos/ai/run",
        json={"confirm": True, "confirmation_id": signature, "batch_by": "folder"},
        headers=headers,
    )
    assert same_request_after_library_change.status_code == 201
    assert [job["id"] for job in same_request_after_library_change.json["jobs"]] == first_job_ids
    with app.extensions["inktime_database"].session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == before_conflict_count

    changed_batch = client.post(
        "/api/v1/photos/ai/run",
        json={"confirm": True, "confirmation_id": signature, "batch_by": "year"},
        headers=headers,
    )
    assert changed_batch.status_code == 409
    assert changed_batch.json["error_code"] == "IDEMPOTENCY_CONFLICT"
    with app.extensions["inktime_database"].session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == before_conflict_count

    _setting(app, "analysis.strategy", "local")
    changed_plan = client.post(
        "/api/v1/photos/ai/run",
        json={"confirm": True, "confirmation_id": signature, "batch_by": "folder"},
        headers=headers,
    )
    assert changed_plan.status_code == 409
    assert changed_plan.json["error_code"] == "IDEMPOTENCY_CONFLICT"
    with app.extensions["inktime_database"].session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == before_conflict_count


def test_full_library_concurrent_request_has_single_enumeration_owner(app, tmp_path, monkeypatch):
    create_admin(app)
    _enable_fake_usable_provider(app)
    now = datetime.now(timezone.utc).isoformat()
    library_id = str(uuid4())
    photo_id = str(uuid4())
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            "INSERT INTO libraries(id,name,root_path,created_at,updated_at) VALUES (?,?,?,?,?)",
            (library_id, "並行預約", "/photos", now, now),
        )
        connection.execute(
            """
            INSERT INTO photos(id,library_id,relative_path,status,eligible,lifecycle_status,
                               local_candidate_score,created_at,updated_at)
            VALUES (?,?,?,'preprocessed',1,'active',?,?,?)
            """,
            (photo_id, library_id, "single.jpg", 10.0, now, now),
        )
    _setting(app, "analysis.ai_mode", "full_library")
    _setting(app, "analysis.ai_daily_photo_limit", 10)
    preview_client = app.test_client()
    login(preview_client)
    signature = _full_library_preview(app, preview_client, "folder")["confirmation_id"]
    monkeypatch.setattr(photos_api, "IDEMPOTENCY_RESERVATION_LEASE_SECONDS", 1)
    monkeypatch.setattr(photos_api, "IDEMPOTENCY_RESERVATION_HEARTBEAT_SECONDS", 0.05)
    photo_repository = app.extensions["inktime_photo_repository"]
    original_enumerate = photo_repository.eligible_photo_batches
    enumeration_started = threading.Event()
    release_enumeration = threading.Event()
    enumeration_calls = 0
    calls_lock = threading.Lock()

    def blocked_enumerate(*args, **kwargs):
        nonlocal enumeration_calls
        with calls_lock:
            enumeration_calls += 1
        enumeration_started.set()
        assert release_enumeration.wait(5)
        return original_enumerate(*args, **kwargs)

    monkeypatch.setattr(photo_repository, "eligible_photo_batches", blocked_enumerate)

    def submit_request():
        with app.test_client() as concurrent_client:
            login(concurrent_client)
            return concurrent_client.post(
                "/api/v1/photos/ai/run",
                json={"confirm": True, "confirmation_id": signature, "batch_by": "folder"},
                headers={
                    "X-CSRF-Token": csrf(concurrent_client),
                    "Idempotency-Key": "concurrent-full-library-key",
                },
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(submit_request)
        assert enumeration_started.wait(5)
        time.sleep(1.5)
        second_response = pool.submit(submit_request).result(timeout=5)
        assert second_response.status_code == 409
        assert second_response.json["error_code"] == "IDEMPOTENCY_IN_PROGRESS"
        release_enumeration.set()
        first_response = first_future.result(timeout=10)

    assert first_response.status_code == 201
    assert enumeration_calls == 1


def test_full_library_in_progress_ledger_resumes_partial_group_creation(client, app, monkeypatch):
    create_admin(app)
    login(client)
    _enable_fake_usable_provider(app)
    now = datetime.now(timezone.utc).isoformat()
    library_id = str(uuid4())
    photo_ids = [str(uuid4()), str(uuid4())]
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            "INSERT INTO libraries(id,name,root_path,created_at,updated_at) VALUES (?,?,?,?,?)",
            (library_id, "部分恢復", "/photos", now, now),
        )
        connection.executemany(
            """
            INSERT INTO photos(id,library_id,relative_path,status,eligible,lifecycle_status,
                               local_candidate_score,created_at,updated_at)
            VALUES (?,?,?,'preprocessed',1,'active',?,?,?)
            """,
            [
                (photo_ids[0], library_id, "group-a/first.jpg", 10.0, now, now),
                (photo_ids[1], library_id, "group-b/second.jpg", 9.0, now, now),
            ],
        )
    _setting(app, "analysis.ai_mode", "full_library")
    _setting(app, "analysis.ai_daily_photo_limit", 10)
    headers = {"X-CSRF-Token": csrf(client), "Idempotency-Key": "partial-resume-key"}
    signature = _full_library_preview(app, client, "folder")["confirmation_id"]
    original_queue_ai = photos_api._queue_ai
    calls = 0

    def fail_after_first(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ValueError("simulated partial group failure")
        return original_queue_ai(*args, **kwargs)

    monkeypatch.setattr(photos_api, "_queue_ai", fail_after_first)
    interrupted = client.post(
        "/api/v1/photos/ai/run", json={"confirm": True, "confirmation_id": signature, "batch_by": "folder"}, headers=headers
    )
    assert interrupted.status_code == 409
    monkeypatch.setattr(photos_api, "_queue_ai", original_queue_ai)
    with app.extensions["inktime_database"].transaction() as connection:
        digest = connection.execute("SELECT sha256 FROM photos WHERE id=?", (photo_ids[1],)).fetchone()[0]
        connection.execute("UPDATE photos SET sha256=? WHERE id=?", ("b" * 64, photo_ids[1]))
    stale = client.post(
        "/api/v1/photos/ai/run", json={"confirm": True, "confirmation_id": signature, "batch_by": "folder"}, headers=headers
    )
    assert stale.status_code == 409 and len(stale.json["failed"]) == 1
    with app.extensions["inktime_database"].transaction() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs WHERE kind='analysis'").fetchone()[0] == 1
        connection.execute("UPDATE photos SET sha256=? WHERE id=?", (digest, photo_ids[1]))
    resumed = client.post(
        "/api/v1/photos/ai/run", json={"confirm": True, "confirmation_id": signature, "batch_by": "folder"}, headers=headers
    )
    assert resumed.status_code == 201
    assert len(resumed.json["jobs"]) == 2
    with app.extensions["inktime_database"].session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs WHERE kind='analysis'").fetchone()[0] == 2
        ledger = connection.execute(
            "SELECT status FROM idempotency_requests WHERE scope_key LIKE 'idempotency:ai-mode-run/full-library-request:%'"
        ).fetchone()
    assert ledger["status"] == "completed"


def test_full_library_without_provider_fails_before_enumeration_or_reservation(
    client, app, monkeypatch
):
    create_admin(app)
    login(client)
    _setting(app, "analysis.ai_mode", "full_library")
    photo_repository = app.extensions["inktime_photo_repository"]

    def unexpected_enumeration(*_args, **_kwargs):
        raise AssertionError("Provider gate must run before full-library enumeration")

    monkeypatch.setattr(photo_repository, "eligible_photo_batches", unexpected_enumeration)
    unconfirmed = client.post(
        "/api/v1/photos/ai/run",
        json={},
        headers={"X-CSRF-Token": csrf(client)},
    )
    response = client.post(
        "/api/v1/photos/ai/run",
        json={"confirm": True, "batch_by": "folder"},
        headers={
            "X-CSRF-Token": csrf(client),
            "Idempotency-Key": "no-provider-full-library",
        },
    )

    assert unconfirmed.status_code == 409
    assert unconfirmed.json["error_code"] == "VLM-008"
    assert response.status_code == 409
    assert {key: response.json[key] for key in ("error_code", "message")} == {
        "error_code": "VLM-008",
        "message": "目前沒有已啟用且設定完整的 Vision Provider",
    }
    assert "模型設定" in response.json["user_error"]["title"]
    with app.extensions["inktime_database"].session() as connection:
        assert int(connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]) == 0
        assert int(connection.execute("SELECT COUNT(*) FROM idempotency_requests").fetchone()[0]) == 0


def test_concurrent_full_library_without_provider_is_deterministic_and_side_effect_free(app):
    create_admin(app)
    _setting(app, "analysis.ai_mode", "full_library")

    def submit_request():
        with app.test_client() as concurrent_client:
            login(concurrent_client)
            return concurrent_client.post(
                "/api/v1/photos/ai/run",
                json={"confirm": True, "batch_by": "folder"},
                headers={
                    "X-CSRF-Token": csrf(concurrent_client),
                    "Idempotency-Key": "concurrent-no-provider",
                },
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _index: submit_request(), range(2)))

    assert {response.status_code for response in responses} == {409}
    assert {response.json["error_code"] for response in responses} == {"VLM-008"}
    with app.extensions["inktime_database"].session() as connection:
        assert int(connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]) == 0
        assert int(connection.execute("SELECT COUNT(*) FROM idempotency_requests").fetchone()[0]) == 0


def test_thumbnail_cleanup_only_queries_hashes_visible_in_cache(app, tmp_path):
    photo_ids = _scan(app, tmp_path, duplicate=True)
    repository = app.extensions["inktime_photo_repository"]
    first = repository.get_with_path(photo_ids[0])
    second = repository.get_with_path(photo_ids[1])
    with app.extensions["inktime_database"].session() as connection:
        connection.execute("UPDATE photos SET lifecycle_status='missing' WHERE id=?", (photo_ids[1],))

    assert repository.active_hashes_for([str(first["sha256"]), str(second["sha256"]), "not-a-sha"]) == {
        str(first["sha256"]), str(second["sha256"])
    }
