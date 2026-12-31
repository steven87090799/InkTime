"""Behavior regressions for the 2026-10-04 audit, using only fixtures/stubs."""
import json
import pytest
from inktime.app.core.model_upload_guard import assert_upload_allowed, UploadNotAllowedError
from inktime.app.providers.base import ProviderResponse, Usage
from inktime.app.repositories.billable_operations import BillableOperationRepository
from inktime.app.services.jobs import JobService
from tests.conftest import create_admin, csrf, login
from tests.integration.test_jobs import add_photos


def test_estimates_follow_model_prices_and_preserve_unknown():
    service = JobService(None)
    cheap = dict(input_per_million=1, cached_input_per_million=0, output_per_million=2)
    expensive = dict(input_per_million=10, cached_input_per_million=0, output_per_million=20)
    a = service.estimate(10, "single", pricing=cheap)
    b = service.estimate(10, "single", pricing=expensive)
    # Each preview is independently rounded for display. Scaling an already
    # rounded cheap estimate loses precision and is not the billing contract.
    assert a["estimated_input_tokens"] == b["estimated_input_tokens"] == 80000
    assert a["estimated_output_tokens"] == b["estimated_output_tokens"] == 5120
    assert a["average_cost"] == pytest.approx(0.0902)
    assert b["average_cost"] == pytest.approx(0.9024)
    assert service.estimate(10, "single")["average_cost"] is None
    assert service.estimate(10, "local")["average_cost"] == 0
    assert service.estimate(0, "single")["image_calls"] == 0


def test_upload_rechecks_current_privacy_and_job_state(app):
    database = app.extensions["inktime_database"]
    photo = add_photos(app, 1)[0]
    assert_upload_allowed(database.path, photo)
    with database.session() as connection:
        connection.execute("UPDATE photos SET never_upload=1 WHERE id=?", (photo,))
    with pytest.raises(UploadNotAllowedError) as error:
        assert_upload_allowed(database.path, photo)
    assert error.value.not_sent is True
    with database.session() as connection:
        connection.execute("UPDATE photos SET never_upload=0 WHERE id=?", (photo,))
    repository = app.extensions["inktime_job_repository"]
    job = repository.create_maintenance(kind="backup", name="fixture", settings={}, created_by="test")
    assert_upload_allowed(database.path, photo, job)
    repository.cancel(job)
    with pytest.raises(UploadNotAllowedError):
        assert_upload_allowed(database.path, photo, job)


@pytest.mark.parametrize("state", ["auto_excluded", "manually_excluded"])
def test_upload_rechecks_exclusion_even_after_request_was_prepared(app, state):
    database = app.extensions["inktime_database"]
    photo = add_photos(app, 1)[0]
    assert_upload_allowed(database.path, photo)
    with database.session() as connection:
        connection.execute("UPDATE photos SET eligible=0,exclusion_status=?,manual_override=1 WHERE id=?", (state, photo))
    with pytest.raises(UploadNotAllowedError) as error:
        assert_upload_allowed(database.path, photo)
    assert error.value.not_sent


def test_unauthenticated_critical_alerts_are_not_queried_or_rendered(app, client):
    create_admin(app)
    with app.extensions["inktime_database"].session() as connection:
        connection.execute("INSERT INTO job_errors(component,error_code,fingerprint,severity,message,first_seen_at,last_seen_at) VALUES ('private-component','VLM-UNRECONCILED','private-fingerprint','critical','PRIVATE-AUDIT-MARKER','PRIVATE-TIMESTAMP','PRIVATE-TIMESTAMP')")
    public = client.get("/login").get_data(as_text=True)
    assert "PRIVATE-TIMESTAMP" not in public and "需要優先處理" not in public
    login(client)
    private = client.get("/jobs").get_data(as_text=True)
    assert "PRIVATE-TIMESTAMP" in private


def test_no_release_still_returns_authenticated_device_configuration(app, client):
    devices = app.extensions["inktime_device_repository"]
    device, token = devices.create("empty-library", panel_profile="safe_4c")
    response = client.get("/api/device/v1/releases/latest", headers={"Authorization": "Bearer " + token})
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["no_content"] is True and payload["files"] == []
    assert payload["device_config"]["config_version"] == devices.get(device)["config_version"]
    assert client.get("/api/device/v1/releases/latest").status_code == 401


def test_checkpoint_approval_is_admin_only_and_requires_explicit_cost_acceptance(app, client):
    create_admin(app)
    operations = BillableOperationRepository(app.extensions["inktime_database"])
    operation, _ = operations.begin("photo-sha", "request-plan")
    operations.save_response(operation, ProviderResponse("invalid JSON", Usage(20, 8)))
    url = f"/api/v1/paid-operations/{operation}/approve-resend"
    assert client.post(url, json={"reason": "fixture", "accept_additional_cost": True}).status_code in {302, 401, 403}
    login(client)
    headers = {"X-CSRF-Token": csrf(client)}
    assert client.post(url, json={"reason": "fixture"}, headers=headers).status_code == 400
    assert client.post(url, json={"reason": "fixture", "accept_additional_cost": True}, headers=headers).status_code == 200
    assert operations.begin("photo-sha", "request-plan")[0] != operation


def test_restore_guard_fences_requests_until_audited_approval(app, client):
    create_admin(app)
    login(client)
    database = app.extensions["inktime_database"]
    guard = database.path.with_suffix(database.path.suffix + ".paid-reconciliation-required")
    guard.write_text('{"requires_external_billing_reconciliation":true}')
    from inktime.app.services.budgets import BudgetExceeded
    budget = app.extensions["inktime_budget_service"]
    with pytest.raises(BudgetExceeded):
        budget.reserve("test", 0.01)
    response = client.post("/api/v1/paid-operations/restore-reconciled", json={"reason": "fixture billing reconciliation", "accept_additional_cost": True}, headers={"X-CSRF-Token": csrf(client)})
    assert response.status_code == 200 and not guard.exists()
    assert list(database.path.parent.glob(guard.name + ".approved-*"))
    budget.reserve("test", 0.01)


def test_stale_settings_form_cannot_overwrite_new_value(app, client):
    create_admin(app)
    login(client)
    settings = app.extensions["inktime_settings_repository"]
    key = "budget.daily_stop"
    original = next(row for row in settings.all() if row["key"] == key)["updated_at"]
    headers = {"X-CSRF-Token": csrf(client), "X-InkTime-Confirm-Risk": "true", "X-InkTime-Setting-Revisions": json.dumps({key: original})}
    assert client.post("/api/v1/settings", json={key: 11}, headers=headers).status_code == 200
    assert client.post("/api/v1/settings", json={key: 12}, headers=headers).status_code == 409
    assert settings.get(key) == 11


def test_stale_provider_form_does_not_change_key_or_model(app):
    actor = create_admin(app)
    providers = app.extensions["inktime_provider_repository"]
    payload = {"name": "fixture", "base_url": "https://provider.invalid/v1", "model": "fixture-a", "enabled": False, "api_key": "fixture-old-key"}
    provider = providers.save(payload, actor)
    revision = providers.get(provider)["updated_at"]
    providers.save({**payload, "id": provider, "model": "fixture-b", "api_key": "fixture-new-key", "expected_updated_at": revision}, actor)
    with pytest.raises(ValueError, match="CONFIG_CONFLICT"):
        providers.save({**payload, "id": provider, "model": "fixture-c", "expected_updated_at": revision}, actor)
    current = providers.get(provider, include_secret=True)
    assert current["model"] == "fixture-b" and current["api_key"] == "fixture-new-key"


def test_stale_pricing_snapshot_cannot_overwrite_saved_price(app):
    actor = create_admin(app)
    providers = app.extensions["inktime_provider_repository"]
    provider = providers.save({"name": "fixture", "base_url": "https://provider.invalid/v1", "enabled": False}, actor)
    price = {"model": "fixture-a", "input_per_million": 1, "cached_input_per_million": 0, "output_per_million": 2, "batch_multiplier": 0.5}
    providers.save_pricing(provider, {**price, "expected_pricing": {}})
    with pytest.raises(ValueError, match="CONFIG_CONFLICT"):
        providers.save_pricing(provider, {**price, "input_per_million": 10, "expected_pricing": {}})
    assert providers.pricing(provider)["fixture-a"]["input_per_million"] == 1


def test_paid_diagnostic_replay_returns_durable_result_and_rejects_changed_content(app, client, monkeypatch):
    from inktime.app.api import settings as settings_api
    actor = create_admin(app)
    login(client)
    provider = app.extensions["inktime_provider_repository"].save({"name": "fixture", "base_url": "https://provider.invalid/v1", "model": "fixture-model", "enabled": False}, actor)
    calls = []
    def diagnostic(_provider, **kwargs):
        calls.append(kwargs["level"])
        return {"ok": True, "level": kwargs["level"], "message": "fixture result"}
    monkeypatch.setattr(settings_api, "run_provider_contract", diagnostic)
    headers = {"X-CSRF-Token": csrf(client), "Idempotency-Key": "same-diagnostic-key"}
    url = f"/api/v1/providers/{provider}/test"
    first = client.post(url, json={"level": 2}, headers=headers)
    replay = client.post(url, json={"level": 2}, headers=headers)
    assert first.status_code == replay.status_code == 200
    assert first.get_json() == replay.get_json() and calls == [2]
    assert client.post(url, json={"level": 3}, headers=headers).status_code == 409
    assert calls == [2]


def test_provider_rechecks_consent_after_building_body_before_transport(app, tmp_path, monkeypatch):
    from inktime.app.providers.openai_compatible import OpenAICompatibleProvider
    database = app.extensions["inktime_database"]
    photo = add_photos(app, 1)[0]
    provider = OpenAICompatibleProvider(name="fixture", base_url="https://provider.invalid/v1", api_key="fixture")
    def body_builder(**kwargs):
        with database.session() as connection:
            connection.execute("UPDATE photos SET never_upload=1 WHERE id=?", (photo,))
        return {"model": "fixture-model", "messages": []}
    def forbidden_transport(*args, **kwargs):
        raise AssertionError("request must not reach transport")
    monkeypatch.setattr(provider, "build_analysis_request_body", body_builder)
    monkeypatch.setattr(provider, "_send", forbidden_transport)
    try:
        with pytest.raises(UploadNotAllowedError):
            provider.analyze(image_path=tmp_path / "unused.png", model="fixture-model", detail="high", stage="single", upload_guard={"database_path": str(database.path), "photo_id": photo})
    finally:
        provider.close()


@pytest.mark.parametrize("change", ("exclude", "never_upload", "cancel_job"))
def test_provider_rechecks_consent_after_durable_input_archive(app, tmp_path, monkeypatch, change):
    from inktime.app.providers.openai_compatible import OpenAICompatibleProvider
    from inktime.app.repositories import model_evidence

    database = app.extensions["inktime_database"]
    photo = add_photos(app, 1)[0]
    jobs = app.extensions["inktime_job_repository"]
    job = jobs.create_maintenance(kind="backup", name="fixture", settings={}, created_by="test")
    operation, _ = BillableOperationRepository(database).begin("photo-fixture", "request-fixture")
    original_archive = model_evidence.save_model_request

    def archive_then_change_consent(*args, **kwargs):
        original_archive(*args, **kwargs)
        if change == "cancel_job":
            jobs.cancel(job)
        else:
            with database.transaction() as connection:
                if change == "exclude":
                    connection.execute(
                        "UPDATE photos SET eligible=0,exclusion_status='manually_excluded' WHERE id=?",
                        (photo,),
                    )
                else:
                    connection.execute("UPDATE photos SET never_upload=1 WHERE id=?", (photo,))

    calls = []

    def forbidden_transport(*args, **kwargs):
        calls.append(True)
        raise AssertionError("request must not reach transport after consent changes")

    provider = OpenAICompatibleProvider(name="fixture", base_url="https://provider.invalid/v1", api_key="fixture")
    monkeypatch.setattr(model_evidence, "save_model_request", archive_then_change_consent)
    monkeypatch.setattr(provider, "build_analysis_request_body", lambda **kwargs: {"model": "fixture", "messages": []})
    monkeypatch.setattr(provider, "_send", forbidden_transport)
    try:
        with pytest.raises(UploadNotAllowedError) as error:
            provider.analyze(
                image_path=tmp_path / "unused.png", model="fixture", detail="high", stage="single",
                upload_guard={"database_path": str(database.path), "photo_id": photo,
                              "job_id": job, "operation_id": operation},
            )
        assert error.value.not_sent
        assert calls == []
        with database.session() as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM model_request_evidence WHERE operation_id=?", (operation,)
            ).fetchone()[0] == 1
    finally:
        provider.close()



@pytest.mark.parametrize("transport_callback", [True, False])
def test_exact_transport_evidence_is_saved_once_with_callback_fallback(app, tmp_path, monkeypatch, transport_callback):
    from types import SimpleNamespace
    from inktime.app.providers.openai_compatible import OpenAICompatibleProvider
    from inktime.app.repositories import model_evidence
    database = app.extensions["inktime_database"]
    photo_id = add_photos(app, 1)[0]
    operation, _ = BillableOperationRepository(database).begin("evidence-photo", "evidence-plan")
    payload = {"choices": [{"message": {"content": "{}"}}], "usage": {}}
    response = SimpleNamespace(status_code=200, headers={}, text=json.dumps(payload), json=lambda: payload)
    session = SimpleNamespace(post=lambda *args, **kwargs: response)
    provider = OpenAICompatibleProvider(name="evidence", base_url="https://provider.invalid/v1",
                                        api_key="fixture", session=session)
    monkeypatch.setattr(provider, "build_analysis_request_body", lambda **kwargs: {"model": "fixture", "messages": []})
    if not transport_callback:
        monkeypatch.setattr(provider, "_send", lambda *args, **kwargs: response)
    calls = {"request": 0, "response": 0}
    save_request, save_response = model_evidence.save_model_request, model_evidence.save_model_transport_response
    def request(*args, **kwargs):
        calls["request"] += 1
        return save_request(*args, **kwargs)
    def archive(*args, **kwargs):
        calls["response"] += 1
        return save_response(*args, **kwargs)
    monkeypatch.setattr(model_evidence, "save_model_request", request)
    monkeypatch.setattr(model_evidence, "save_model_transport_response", archive)
    provider.analyze(image_path=tmp_path / "unused.jpg", model="fixture", detail="high", stage="single",
                     upload_guard={"database_path": str(database.path), "photo_id": photo_id, "operation_id": operation})
    assert calls == {"request": 1, "response": 1}
    with database.session() as connection:
        row = connection.execute("SELECT request_json,response_json FROM model_request_evidence WHERE operation_id=?",
                                 (operation,)).fetchone()
    assert json.loads(row["request_json"]) == {"model": "fixture", "messages": []}
    assert row["response_json"] == response.text


def test_private_content_blocks_exact_copies_even_after_queue_selection(app):
    database = app.extensions["inktime_database"]
    original, copy = add_photos(app, 2)
    repository = app.extensions["inktime_photo_repository"]
    with database.transaction() as connection:
        connection.execute("UPDATE photos SET sha256=? WHERE id IN (?,?)", ("e" * 64, original, copy))
    assert_upload_allowed(database.path, copy)
    with database.transaction() as connection:
        connection.execute("UPDATE photos SET never_upload=1 WHERE id=?", (original,))
    assert not repository.active_eligible_requested_ids([copy], limit=1)
    with pytest.raises(UploadNotAllowedError):
        assert_upload_allowed(database.path, copy)
    with database.transaction() as connection:
        connection.execute("UPDATE photos SET sha256=? WHERE id=?", ("d" * 64, copy))
    assert_upload_allowed(database.path, copy)
