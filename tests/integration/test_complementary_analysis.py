"""Two explicit lanes, cycle accounting and renewal; all calls use mocks."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
import json

import pytest

from inktime.app.domain.analysis.billing_cycle import billing_cycle
from inktime.app.providers.openai_compatible import ProviderHTTPError
from inktime.app.services.openai_budget import OpenAIBudgetExceeded
from tests.conftest import create_admin, csrf, login
from tests.integration.test_analysis_backfill import save_result
from tests.integration.test_openai_direct import save_direct, ResponsesBatch
from tests.integration.test_seasonal_analysis import _photo
from tests.unit.test_batch_analysis_lifecycle import _prepare_photos


def setup_dual(app, **updates):
    service = app.extensions["inktime_complementary_analysis_service"]
    actor = create_admin(app)
    direct_id = save_direct(app, supports_batch=True)
    router_id = service.providers.repository.save({"id": "daily-free", "name": "Daily OpenRouter", "kind": "openrouter",
        "base_url": "https://openrouter.ai/api/v1", "model": "openrouter/free", "api_key": "mock-only-router-key"}, actor)
    service.configure({"analysis.complementary_enabled": True, "analysis.openai_provider_id": direct_id,
        "analysis.daily_openrouter_provider_id": router_id, "analysis.openai_backfill_enabled": True,
        "analysis.openai_backfill_chunk": 2, **updates}, actor)
    return service, actor


def record_cost(app, cost, *, provider_id="direct-test", started_at=None):
    return app.extensions["inktime_usage_repository"].record(provider="mock", provider_id=provider_id, model="gpt-6-luna",
        job_id=None, photo_id=None, request_type="test", input_tokens=100, output_tokens=10, cached_tokens=0,
        estimated_cost=cost, actual_cost=None, started_at=started_at or datetime.now().astimezone().isoformat(),
        latency_ms=1, status="completed", cost_source="estimated" if cost is not None else "unknown")


def setup_monthly(app, *, split=False, **updates):
    service = app.extensions["inktime_complementary_analysis_service"]
    actor = create_admin(app)
    primary = save_direct(app, supports_batch=True)
    secondary = save_direct(app, id="second", name="Second", api_key="mock-second-account", supports_batch=True) if split else ""
    service.configure({"analysis.complementary_enabled": True, "analysis.openai_backfill_enabled": True,
                       "analysis.openai_backfill_policy": "monthly_split" if split else "monthly_shared",
                       "analysis.openai_provider_id": primary, "analysis.openai_secondary_provider_id": secondary,
                       **updates}, actor)
    return service, actor


def test_monthly_display_priority_reaches_the_rest_and_reuses_content(app):
    service, _ = setup_monthly(app)
    today = app.extensions["inktime_seasonal_analysis_service"].today()
    assert not app.extensions["inktime_seasonal_analysis_service"].enabled()
    tomorrow = today + timedelta(days=1)
    _photo(app, "tomorrow", tomorrow.strftime("2000-%m-%d"))
    _photo(app, "today", today.strftime("2000-%m-%d"))
    _photo(app, "old", (today + timedelta(days=30)).strftime("1980-%m-%d"))
    _photo(app, "done", today.strftime("2000-%m-%d"))
    _photo(app, "done-copy", same_as="done")
    _photo(app, "private", today.strftime("2000-%m-%d"))
    save_result(app, "done")
    with service.repository.database.transaction() as con:
        con.execute("UPDATE photos SET never_upload=1 WHERE id='private'")
    job = service.ensure()["job_id"]
    items = service.jobs.claim(job, "worker", 3)
    assert [i["photo_id"] for i in items] == ["today", "tomorrow", "old"]
    for item in items:
        save_result(app, item["photo_id"])
        assert service.jobs.complete_item(job, item["id"], {"stage": "single"}, worker_id="worker")
    assert service.ensure()["reason"] == "queue_completed"
    assert service.ensure()["reason"] == "no_missing_items"
    assert service.budgets.openai.snapshot()["stop_at"] == 40


@pytest.mark.parametrize("schema_version", [3, 4, 5, 6])
def test_monthly_upgrade_skips_unarchived_model_history_and_identical_copies(app, schema_version):
    from inktime.app.core.model_upload_guard import assert_upload_allowed
    from inktime.app.repositories.billable_operations import BillableOperationRepository, SavedModelResultAvailableError
    from tests.unit.test_analysis_schema import legacy_v4_result, valid_result

    service, _ = setup_monthly(app)
    sha = _photo(app, "already-seen")
    _photo(app, "same-bytes", same_as="already-seen")
    _photo(app, "needs-a2")
    save_result(app, "already-seen", side_caption="舊的短句。")
    old = valid_result(schema_version=schema_version, side_caption="舊的短句。")
    if schema_version < 6:
        del old["display_exclusion"]
        old["side_caption"] = "照片保留下來的舊短句。"
    if schema_version == 4:
        old = legacy_v4_result(side_caption=old["side_caption"])
    with service.repository.database.transaction() as con:
        con.execute("DELETE FROM model_analysis_results WHERE content_sha256=?", (sha,))
        con.execute("UPDATE photo_analysis SET schema_version=?,score_kind=?,content_sha256=NULL,raw_json=?,side_caption=? "
                    "WHERE photo_id='already-seen'", (schema_version, "legacy" if schema_version == 3 else "semantic",
                                                     json.dumps(old), old["side_caption"]))
    assert service.repository.covered(sha)
    assert [r["id"] for r in service.repository.candidates(10, display_from=date(2026, 11, 25))] == ["needs-a2"]
    with pytest.raises(SavedModelResultAvailableError):
        BillableOperationRepository(service.repository.database).begin(sha, "new-a2", guard_paid_photo=True, reuse_completed=True)
    with pytest.raises(SavedModelResultAvailableError):
        assert_upload_allowed(service.repository.database.path, "same-bytes", reuse_completed=True)
    restored = service.photos.inherit_existing_analysis("same-bytes", None, semantic_only=True, match_plan=False)
    assert restored["side_caption"] == old["side_caption"]
    assert "visible_detail" not in restored


def test_monthly_cursor_wraps_calendar_and_rechecks_skipped_older_rows(app):
    service, _ = setup_monthly(app)
    _photo(app, "jan", "2000-01-01")
    _photo(app, "leap", "2000-02-29")
    _photo(app, "other", "1980-10-01")
    repo = service.repository
    first = repo.candidates(1, display_from=date(2023, 12, 31))
    assert first[0]["id"] == "jan"
    with repo.database.transaction() as con:
        repo.advance(con, first)
    assert repo.candidates(1, display_from=date(2023, 12, 31))[0]["id"] == "other"
    assert repo.candidates(1, display_from=date(2024, 2, 28))[0]["id"] == "leap"
    assert repo.candidates(1, display_from=date(2023, 2, 28), nearby_days=1)[0]["id"] == "leap"
    with repo.database.transaction() as con:
        con.execute("UPDATE photos SET local_candidate_score=99 WHERE id='other'")
    assert repo.candidates(1, display_from=date(2023, 12, 31), ranked_only=True)[0]["id"] == "other"


def test_monthly_send_boundary_rechecks_library_and_account_pause(app):
    from inktime.app.core.model_upload_guard import assert_upload_allowed, UploadNotAllowedError, UploadPausedError
    service, _ = setup_monthly(app, split=True)
    sha = _photo(app, "selected")
    job = service.ensure()["job_id"]
    database = service.repository.database
    assert_upload_allowed(database.path, "selected", job, expected_content_sha256=sha)
    service._pause_for_error(ProviderHTTPError("credit exhausted", "API_CREDIT_EXHAUSTED", http_status=429), job)
    with pytest.raises(UploadPausedError):
        assert_upload_allowed(database.path, "selected", job, expected_content_sha256=sha)
    with database.transaction() as con:
        con.execute("UPDATE libraries SET enabled=0 WHERE id='seasonal'")
    with pytest.raises(UploadNotAllowedError):
        assert_upload_allowed(database.path, "selected", expected_content_sha256=sha)


def test_monthly_shared_reconciles_partial_grant_and_resumes_only_missing_on_renewal(app, client, monkeypatch):
    service, _ = setup_monthly(app, **{"openai_budget.cycle_months": 12, "openai_budget.stop_percent": 85,
                                       "openai_budget.daily_limit": 1, "openai_budget.auto_resume": False})
    budget = service.budgets.openai
    record_cost(app, 3)
    start = budget.snapshot()["start"]
    payload = {"account": "", "cycle_start": start, "remaining": 5}
    path = "/api/v1/analysis/complementary/balance"
    login(client)
    assert client.post(path, json=payload).status_code == 403
    headers = {"X-CSRF-Token": csrf(client)}
    assert client.post(path, json={**payload, "cycle_start": "previous"}, headers=headers).status_code == 409
    response = client.post(path, json=payload, headers=headers)
    assert response.status_code == 200
    assert response.get_json()["budget"]["remaining"] == 5
    service.budgets.reserve("old-pending", .5, provider_id="direct-test")
    assert budget.snapshot()["remaining"] == 4.5
    budget.record_balance("", start, 0)
    _photo(app, "stored")
    _photo(app, "missing")
    save_result(app, "stored")
    assert service.ensure()["job_id"] is None
    assert service.repository.control()["pause_kind"] == "settlement"
    assert service.ensure()["job_id"] is None
    real_snapshot = budget.snapshot
    new_month = datetime.fromisoformat(real_snapshot()["end"]) + timedelta(seconds=1)
    monkeypatch.setattr(budget, "snapshot", lambda **kwargs: real_snapshot(now=new_month, **kwargs))
    assert budget.snapshot()["remaining"] == 39.5
    job = service.ensure()["job_id"]
    assert [i["photo_id"] for i in service.jobs.list_items(job)] == ["missing"]


def test_split_limits_are_atomic_and_select_second_when_first_cannot_fund_one_photo(app):
    service, actor = setup_monthly(app, split=True)
    service.settings.update("budget.daily_stop", 100, changed_by=actor, source_ip="test")
    record_cost(app, 19.50)
    def reserve(identifier):
        try:
            service.budgets.reserve(identifier, .4, provider_id="direct-test")
            return True
        except OpenAIBudgetExceeded as exc:
            assert exc.pause_kind == "account"
            return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(reserve, ["left", "right"])) == [False, True]
    record_cost(app, .09999)
    _photo(app, "next")
    job = service.ensure()["job_id"]
    assert json.loads(service.jobs.get(job)["analysis_spec_json"])["provider_route"][0]["provider_id"] == "second"
    assert service.budgets.openai.snapshot()["accounts"]["second"]["remaining"] == 20


def test_split_refusal_reassigns_only_unexecuted_photos(app):
    service, _ = setup_monthly(app, split=True)
    _photo(app, "unpaid")
    sha = _photo(app, "uncertain")
    first = service.ensure()["job_id"]
    from inktime.app.repositories.billable_operations import BillableOperationRepository
    BillableOperationRepository(service.repository.database).begin(sha, "uncertain-response")
    service._pause_for_error(ProviderHTTPError("credit exhausted", "API_CREDIT_EXHAUSTED", http_status=429), first)
    service.jobs.request_pause(first)
    second = service.ensure()["job_id"]
    assert first != second
    assert [i["photo_id"] for i in service.jobs.list_items(second)] == ["unpaid"]
    assert json.loads(service.jobs.get(second)["analysis_spec_json"])["provider_route"][0]["provider_id"] == "second"
    assert service.repository.has_uncertain_content(sha)
    assert service.budgets.openai.snapshot()["accounts"]["direct-test"]["held"]


def test_split_renewal_and_balance_calibration_are_per_account(app):
    service, actor = setup_monthly(app, split=True, **{"openai_budget.cycle_anchor": "2026-01-01",
                                                       "openai_budget.secondary_anchor": "2026-01-15"})
    budget = service.budgets.openai
    state = budget.snapshot()
    budget.record_balance("second", state["accounts"]["second"]["start"], 2)
    assert budget.snapshot()["remaining"] == 22
    earlier = budget.snapshot(now=datetime.fromisoformat("2026-01-14T18:00:00+08:00"))
    later = budget.snapshot(now=datetime.fromisoformat("2026-01-15T01:00:00+08:00"))
    assert earlier["start"] == later["start"]
    assert earlier["accounts"]["second"]["start"] != later["accounts"]["second"]["start"]
    with pytest.raises(ValueError, match="不同帳戶"):
        service.configure({"analysis.openai_secondary_provider_id": "direct-test"}, actor)


def test_monthly_batch_on_second_account_imports_once_and_preserves_held_batch(app, tmp_path, monkeypatch):
    service, actor = setup_monthly(app, split=True, **{"analysis.openai_backfill_chunk": 1})
    _prepare_photos(app, tmp_path, 2)
    first, second = ResponsesBatch(), ResponsesBatch()
    def reject(*args, **kwargs):
        raise ProviderHTTPError("credit exhausted", "API_CREDIT_EXHAUSTED", http_status=429)
    monkeypatch.setattr(first, "create_batch", reject)
    monkeypatch.setattr(service.batch, "_provider", lambda provider_id, plan, **kwargs: first if provider_id == "direct-test" else second)
    service.configure({"analysis.openai_backfill_mode": "batch", "analysis.openai_batch_consent": True}, actor)
    held = service.ensure()["job_id"]
    assert service.jobs.get(held)["status"] == "paused"
    funded = service.ensure()["job_id"]
    batch = service.batch.batches.list_for_job(funded)[0]
    assert batch["provider_id"] == "second"
    service.batch.poll_due()
    assert service.batch.import_batch(batch["id"])["success"] == 1
    service.batch.import_batch(batch["id"])
    assert second.batch_counter == 1
    assert service.jobs.get(held)["status"] == "paused"


def test_billing_cycle_clamps_month_end_without_drifting_and_supports_yearly():
    feb = billing_cycle("2026-01-31", 1, "Asia/Taipei", datetime.fromisoformat("2026-02-28T00:00:00+08:00"))
    assert feb["start"].startswith("2026-02-27T16:00") and feb["end"].startswith("2026-03-30T16:00")
    leap = billing_cycle("2024-02-29", 12, "Asia/Taipei", datetime.fromisoformat("2027-02-28T12:00:00+08:00"))
    assert leap["end"].startswith("2028-02-28T16:00")
    before = billing_cycle("2026-10-15", 1, "Asia/Taipei", datetime.fromisoformat("2026-10-14T23:59:59+08:00"))
    assert before["end"].startswith("2026-10-14T16:00")


def test_explicit_routes_free_price_fence_and_original_routes_are_preserved(app):
    service, _ = setup_dual(app)
    daily = app.extensions["inktime_seasonal_analysis_service"]
    assert daily.window() == 0
    plan = daily._plan()
    assert len(plan["provider_route"]) == 1 and plan["provider_route"][0]["provider_id"] == "daily-free"
    assert plan["provider_route"][0]["complementary_lane"] == "openrouter_daily"
    router = service.providers.build_router(plan["provider_route"])
    try:
        assert len(router.channels) == 1
        assert router.channels[0].provider.options["free_only"] is True
        assert router.channels[0].provider.options["max_price"]["image"] == 0
    finally:
        router.close()
    assert not service.providers.repository.get("daily-free")["options"].get("free_only")
    assert service.settings.get("analysis.seasonal_window_days") == 5
    assert app.extensions["inktime_analysis_backfill_service"].ensure()["reason"] == "free_quota_reserved_for_tomorrow"


def test_oldest_first_preserves_completion_across_providers_and_restarts(app):
    service, _ = setup_dual(app)
    _photo(app, "done", "1990-01-01")
    _photo(app, "done-copy", "1991-01-01", same_as="done")
    save_result(app, "done")
    _photo(app, "new", "2026-10-30")
    _photo(app, "old", "1999-01-01")
    job_id = service.ensure()["job_id"]
    assert {row["photo_id"] for row in service.jobs.list_items(job_id)} == {"old", "new"}
    assert service.jobs.claim(job_id, "test-worker", 1)[0]["photo_id"] == "old"
    assert service.ensure()["job_id"] == job_id
    plan = json.loads(service.jobs.get(job_id)["analysis_spec_json"])
    assert plan["model"] == "gpt-6-luna" and len(plan["provider_route"]) == 1
    assert plan["provider_route"][0]["provider_id"] == "direct-test"


def test_concurrent_enqueues_and_budget_reservations_cannot_double_spend(app):
    service, _ = setup_dual(app, **{"openai_budget.cycle_limit": 1, "openai_budget.stop_percent": 100})
    _photo(app, "one")
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: service.ensure(), range(2)))
    assert len(service.repository.active_jobs()) == 1

    def reserve(name):
        try:
            service.budgets.reserve(name, .6, provider_id="direct-test")
            return True
        except OpenAIBudgetExceeded:
            return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(reserve, ["left", "right"])) == [False, True]
    assert service.budgets.openai.snapshot()["reserved"] == pytest.approx(.6)


def test_retained_receipts_survive_usage_cleanup_and_reconciliation_replaces_cost(app):
    service, _ = setup_dual(app)
    usage_id = record_cost(app, None)
    assert service.budgets.openai.snapshot()["unknown_count"] == 1
    with service.repository.database.transaction() as connection:
        connection.execute("UPDATE api_usage SET estimated_cost=.75,cost_source='estimated' WHERE id=?", (usage_id,))
    record_cost(app, 9, provider_id="daily-free")
    assert service.budgets.openai.snapshot()["known"] == .75
    with service.repository.database.transaction() as connection:
        connection.execute("DELETE FROM api_usage")
    state = service.budgets.openai.snapshot()
    assert state["known"] == .75 and state["unknown_count"] == 0


def test_openai_stop_does_not_block_free_daily_reservations(app):
    service, _ = setup_dual(app, **{"openai_budget.cycle_limit": 1})
    record_cost(app, 1)
    _photo(app, "tomorrow", "2000-12-31")
    seasonal = app.extensions["inktime_seasonal_analysis_service"]
    job_id = seasonal.ensure(datetime.fromisoformat("2026-12-31").date())["job_id"]
    service.budgets.assert_request_allowed(job_id, "tomorrow")
    service.budgets.reserve("free", 0, job_id=job_id, photo_id="tomorrow", provider_id="daily-free")
    with pytest.raises(OpenAIBudgetExceeded):
        service.budgets.reserve("paid", .001, provider_id="direct-test")


def test_late_batch_cost_is_counted_on_receipt_and_unknown_holds_survive_renewal(app):
    service, _ = setup_dual(app)
    record_cost(app, .7, started_at="2025-01-01T00:00:00+00:00")
    assert service.budgets.openai.snapshot()["known"] == .7
    service.budgets.reserve("ambiguous", .4, provider_id="direct-test")
    future = service.budgets.openai.snapshot(now=datetime.fromisoformat("2028-01-01T12:00:00+08:00"))
    assert future["known"] == 0 and future["reserved"] == .4


def test_old_daily_queue_is_released_without_retrying_sent_or_unknown_photos(app):
    service, _ = setup_dual(app)
    _photo(app, "yesterday", "2020-10-21")
    seasonal = app.extensions["inktime_seasonal_analysis_service"]
    job_id = seasonal.ensure(datetime.fromisoformat("2026-10-21").date())["job_id"]
    seasonal.ensure(datetime.fromisoformat("2026-10-22").date())
    old = service.jobs.list_items(job_id)[0]
    assert old["status"] == "cancelled" and old["error_code"] == "DAILY-DEFERRED"
    assert service.repository.candidates(5)[0]["id"] == "yesterday"


def test_daily_queues_only_exact_tomorrow_for_all_years_and_hands_off_unpaid_items(app):
    service, _ = setup_dual(app)
    _photo(app, "tomorrow-old", "2000-12-31")
    _photo(app, "tomorrow-new", "2020-12-31")
    _photo(app, "adjacent", "2020-12-30")
    background = service.ensure()["job_id"]
    service.jobs.transition(background, {"running"}, "budget_exceeded", "test")
    daily = app.extensions["inktime_seasonal_analysis_service"].ensure(datetime.fromisoformat("2026-12-31").date())["job_id"]
    assert {row["photo_id"] for row in service.jobs.list_items(daily)} == {"tomorrow-old", "tomorrow-new"}
    assert any(row["error_code"] == "DAILY-HANDOFF" for row in service.jobs.list_items(background))


def test_budget_renewal_resumes_only_automatic_pause_and_keeps_unknown_reservations(app, monkeypatch):
    service, actor = setup_dual(app)
    _photo(app, "old")
    job_id = service.ensure()["job_id"]
    state = service.budgets.openai.snapshot()
    service._pause_for_error(OpenAIBudgetExceeded("cycle", "budget reached"), job_id)
    service.jobs.transition(job_id, {"running"}, "budget_exceeded", "test")
    original = service.budgets.openai.snapshot
    monkeypatch.setattr(service.budgets.openai, "snapshot", lambda **kwargs: {**original(**kwargs), "start": "next-cycle"})
    assert service.ensure()["job_id"] == job_id
    assert service.jobs.get(job_id)["status"] == "running"
    service.job_service.pause(job_id)
    assert service.repository.control()["pause_kind"] == "manual"
    monkeypatch.setattr(service.budgets.openai, "snapshot", lambda **kwargs: {**original(**kwargs), "start": "another-cycle"})
    assert service.ensure()["job_id"] is None
    assert service.jobs.get(job_id)["status"] == "paused"
    service.resume(actor)
    assert service.jobs.get(job_id)["status"] == "running"
    assert state["start"] != "next-cycle"


def test_credit_pause_allows_only_one_automatic_resume_per_cycle(app, monkeypatch):
    service, _ = setup_dual(app, **{"analysis.openai_backfill_concurrency": 3})
    _photo(app, "credit")
    job_id = service.ensure()["job_id"]
    rejected = ProviderHTTPError("credit exhausted", "API_CREDIT_EXHAUSTED", http_status=429)
    service._pause_for_error(rejected, job_id)
    service.jobs.request_pause(job_id)
    assert service.ensure()["job_id"] is None
    original = service.budgets.openai.snapshot
    monkeypatch.setattr(service.budgets.openai, "snapshot", lambda **kwargs: {**original(**kwargs), "start": "next-cycle"})
    assert service.ensure()["job_id"] == job_id
    assert json.loads(service.jobs.get(job_id)["settings_json"])["concurrency"] == 1
    service._pause_for_error(rejected, job_id)
    service.jobs.request_pause(job_id)
    assert service.ensure()["job_id"] is None
    assert service.repository.control()["credit_attempt_cycle"] == "next-cycle"


def test_custom_settings_api_requires_csrf_validates_dates_and_never_exposes_keys(app, client):
    service, _ = setup_dual(app)
    login(client)
    path = "/api/v1/analysis/complementary/settings"
    assert client.post(path, json={"openai_budget.cycle_limit": 12}).status_code == 403
    headers = {"X-CSRF-Token": csrf(client)}
    assert client.post(path, json={"openai_budget.cycle_anchor": "2026-02-30"}, headers=headers).status_code == 409
    assert client.post(path, json={"openai_budget.cycle_limit": 12.5, "openai_budget.cycle_anchor": "2026-10-17",
        "openai_budget.cycle_months": 2, "openai_budget.stop_percent": 95, "openai_budget.daily_limit": 2}, headers=headers).status_code == 200
    page = client.get("/analysis/missing").get_data(as_text=True)
    assert 'name="openai_budget.cycle_limit"' in page and "2026-10-17" in page
    assert "sk-native-private" not in page and "mock-only-router-key" not in page
    assert client.post(path, json={"analysis.openai_backfill_mode": "batch"}, headers=headers).status_code == 409
    assert service.settings.get("analysis.openai_backfill_mode") == "realtime"


def test_automatic_batch_has_explicit_consent_and_preserves_credit_rejection_for_renewal(app, tmp_path, monkeypatch):
    service, actor = setup_dual(app)
    _prepare_photos(app, tmp_path, 1)
    batch, fake = service.batch, ResponsesBatch()
    monkeypatch.setattr(batch, "_provider", lambda *args, **kwargs: fake)
    service.configure({"analysis.openai_backfill_mode": "batch", "analysis.openai_batch_consent": True}, actor)
    counts = {"calls": 0}
    original_create = fake.create_batch
    def no_credit(*args, **kwargs):
        counts["calls"] += 1
        raise ProviderHTTPError("credit exhausted", "API_CREDIT_EXHAUSTED", http_status=429)
    monkeypatch.setattr(fake, "create_batch", no_credit)
    job_id = service.ensure()["job_id"]
    assert counts["calls"] == 1
    assert service.repository.control()["pause_kind"] == "credit"
    assert service.jobs.get(job_id)["status"] == "paused"
    assert service.ensure()["job_id"] is None and counts["calls"] == 1
    assert all(item["status"] == "pending" for item in service.jobs.list_items(job_id))
    original_snapshot = service.budgets.openai.snapshot
    monkeypatch.setattr(service.budgets.openai, "snapshot", lambda **kwargs: {**original_snapshot(**kwargs), "start": "next-cycle"})
    monkeypatch.setattr(fake, "create_batch", original_create)
    assert service.ensure()["job_id"] == job_id
    batch.poll_due()
    with service.repository.database.session() as connection:
        remote = connection.execute("SELECT remote_batch_id FROM analysis_batches WHERE job_id=?", (job_id,)).fetchone()[0]
    assert remote is not None


@pytest.mark.parametrize("batch_mode", [False, True])
def test_pause_during_candidate_read_rolls_back_enqueue(app, tmp_path, monkeypatch, batch_mode):
    service, actor = setup_dual(app)
    _prepare_photos(app, tmp_path, 1)
    if batch_mode:
        service.configure({"analysis.openai_backfill_mode": "batch", "analysis.openai_batch_consent": True}, actor)
    candidates = service.repository.candidates
    def pause_before_return(limit):
        rows = candidates(limit)
        service.configure({"analysis.openai_backfill_enabled": False}, actor)
        return rows
    monkeypatch.setattr(service.repository, "candidates", pause_before_return)
    monkeypatch.setattr(service.batch, "_provider", lambda *a, **k: ResponsesBatch())
    assert service.ensure()["job_id"] is None
    assert service.repository.active_jobs() == []
    assert service.repository.control()["pause_kind"] == "manual"
    with service.repository.database.session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM analysis_batches").fetchone()[0] == 0


def test_pause_waits_for_inflight_submission_and_fences_later_requests(app, tmp_path, monkeypatch):
    from threading import Event
    service, actor = setup_dual(app)
    _prepare_photos(app, tmp_path, 1)
    service.configure({"analysis.openai_backfill_mode": "batch", "analysis.openai_batch_consent": True}, actor)
    fake = ResponsesBatch()
    monkeypatch.setattr(service.batch, "_provider", lambda *a, **k: fake)
    entered, finish, pausing = Event(), Event(), Event()
    original_create = fake.create_batch
    def create(*args, **kwargs):
        entered.set()
        assert finish.wait(10)
        return original_create(*args, **kwargs)
    def pause():
        pausing.set()
        return service.configure({"analysis.openai_backfill_enabled": False}, actor)
    monkeypatch.setattr(fake, "create_batch", create)
    with ThreadPoolExecutor(max_workers=2) as pool:
        submission = pool.submit(service.ensure)
        try:
            assert entered.wait(10)
            paused = pool.submit(pause)
            assert pausing.wait(10)
            assert not paused.done()
        finally:
            finish.set()
        assert submission.result()["job_id"]
        assert paused.result()["settings_saved"]
    assert fake.batch_counter == 1
    assert service.ensure()["job_id"] is None and fake.batch_counter == 1
    # Remote polling/import is still allowed for work accepted before the pause.
    assert service.batch.poll_due()["polled"] == 1


def test_revoke_batch_consent_after_preparation_prevents_upload(app, tmp_path, monkeypatch):
    service, actor = setup_dual(app)
    _prepare_photos(app, tmp_path, 1)
    service.configure({"analysis.openai_backfill_mode": "batch", "analysis.openai_batch_consent": True}, actor)
    fake = ResponsesBatch()
    monkeypatch.setattr(service.batch, "_provider", lambda *a, **k: fake)
    submit = service.batch._submit_one

    def revoke_before_submit(*args):
        service.configure({"analysis.openai_backfill_mode": "realtime", "analysis.openai_batch_consent": False}, actor)
        return submit(*args)

    monkeypatch.setattr(service.batch, "_submit_one", revoke_before_submit)
    service.ensure()
    monkeypatch.setattr(service.batch, "_submit_one", submit)
    service.batch.poll_due()
    assert service.settings.get("analysis.openai_batch_consent") is False
    assert fake.custom_ids == [] and fake.batch_counter == 0


def test_pause_after_batch_preparation_prevents_upload_and_retains_resume(app, tmp_path, monkeypatch):
    service, actor = setup_dual(app)
    _prepare_photos(app, tmp_path, 1)
    service.configure({"analysis.openai_backfill_mode": "batch", "analysis.openai_batch_consent": True}, actor)
    fake = ResponsesBatch()
    monkeypatch.setattr(service.batch, "_provider", lambda *a, **k: fake)
    submit = service.batch._submit_one
    def pause_before_submit(*args):
        service.configure({"analysis.openai_backfill_enabled": False}, actor)
        return submit(*args)
    monkeypatch.setattr(service.batch, "_submit_one", pause_before_submit)
    job_id = service.ensure()["job_id"]
    assert fake.custom_ids == [] and fake.batch_counter == 0
    assert service.repository.control()["pause_kind"] == "manual"
    service.resume(actor)
    monkeypatch.setattr(service.batch, "_submit_one", submit)
    service.batch.poll_due()
    assert fake.batch_counter == 1
    assert service.jobs.get(job_id)["status"] == "running"


@pytest.mark.parametrize("provider_id", ["daily-free", "direct-test"])
def test_pure_stop_does_not_validate_broken_provider_or_disabled_ai(app, provider_id):
    service, actor = setup_dual(app)
    with service.repository.database.transaction() as connection:
        connection.execute("UPDATE providers SET enabled=0 WHERE id=?", (provider_id,))
    service.settings.update("analysis.execution_mode", "disabled", changed_by=actor, source_ip="test")
    assert service.configure({"analysis.openai_backfill_enabled": False}, actor)["settings_saved"]
    assert service.repository.control()["pause_kind"] == "manual"
    assert not service.settings.get("analysis.openai_backfill_enabled")


@pytest.mark.parametrize("lost_link", [False, True])
def test_budget_pause_reclassification_preserves_original_job(app, monkeypatch, lost_link):
    service, _ = setup_dual(app)
    _photo(app, "held")
    job_id = service.ensure()["job_id"]
    service._pause_for_error(OpenAIBudgetExceeded("daily", "daily"), job_id)
    service.jobs.transition(job_id, {"running"}, "budget_exceeded", "test")
    if lost_link:
        with service.repository.database.transaction() as connection:
            connection.execute("UPDATE openai_backfill_control SET resume_job_id=NULL WHERE id=1")
    state = service.budgets.openai.snapshot()
    state.update(start="next-cycle", day_start="next-day", effective=state["stop_at"])
    monkeypatch.setattr(service.budgets.openai, "snapshot", lambda **kwargs: state)
    assert service.ensure()["job_id"] is None
    assert service.repository.control()["pause_kind"] == "cycle"
    assert service.repository.control()["resume_job_id"] == job_id
    state.update(start="later-cycle", effective=0)
    assert service.ensure()["job_id"] == job_id
    assert service.jobs.get(job_id)["status"] == "running"
    assert len(service.repository.active_jobs()) == 1


@pytest.mark.parametrize("remote_file", ["expired", "missing", "valid", "unknown", "expired_after_revocation"])
@pytest.mark.parametrize("intervening_timeout", [False, True])
def test_batch_renewal_refreshes_only_definitely_unsubmitted_expired_input(app, tmp_path, monkeypatch, remote_file, intervening_timeout):
    service, actor = setup_dual(app)
    _prepare_photos(app, tmp_path, 1)
    service.configure({"analysis.openai_backfill_mode": "batch", "analysis.openai_batch_consent": True}, actor)
    fake = ResponsesBatch()
    monkeypatch.setattr(service.batch, "_provider", lambda *a, **k: fake)
    original_upload, original_create = fake.upload_batch_file, fake.create_batch
    uploads, submissions = [], []
    def upload(path):
        original_upload(path)
        uploads.append(str(path))
        return f"file-{len(uploads)}"
    def reject(*a, **k):
        raise ProviderHTTPError("no credit", "API_CREDIT_EXHAUSTED", http_status=429)
    monkeypatch.setattr(fake, "upload_batch_file", upload)
    monkeypatch.setattr(fake, "create_batch", reject)
    job_id = service.ensure()["job_id"]
    def retrieve(file_id):
        if remote_file == "missing":
            raise ProviderHTTPError("missing", "FILE-MISSING", http_status=404)
        if remote_file == "unknown":
            raise ProviderHTTPError("timeout", "VLM-AMBIGUOUS", ambiguous=True)
        return {"id": file_id, "expires_at": 1 if remote_file.startswith("expired") else 99999999999}
    def create(file_id, **kwargs):
        submissions.append(file_id)
        return original_create(file_id, **kwargs)
    monkeypatch.setattr(fake, "retrieve_file", retrieve)
    monkeypatch.setattr(fake, "create_batch", create)
    snapshot = service.budgets.openai.snapshot
    monkeypatch.setattr(service.budgets.openai, "snapshot", lambda **kwargs: {**snapshot(**kwargs), "start": "next-cycle"})
    assert service.ensure()["job_id"] == job_id
    if intervening_timeout:
        def metadata_timeout(_file_id):
            raise ProviderHTTPError("metadata timeout", "FILE-TIMEOUT", ambiguous=True)
        monkeypatch.setattr(fake, "retrieve_file", metadata_timeout)
        service.batch.poll_due()
        assert submissions == []
        monkeypatch.setattr(fake, "retrieve_file", retrieve)
    if remote_file == "expired_after_revocation":
        service.configure({"analysis.openai_backfill_mode": "realtime", "analysis.openai_batch_consent": False}, actor)
        service.batch.poll_due()
        assert len(uploads) == 1 and submissions == []
        return
    service.batch.poll_due()
    assert len(uploads) == (2 if remote_file in {"expired", "missing"} else 1)
    assert submissions == ([] if remote_file == "unknown" else ["file-2" if len(uploads) == 2 else "file-1"])


def test_automatic_batch_import_rebuilds_the_frozen_lane_and_never_resubmits(app, tmp_path, monkeypatch):
    service, actor = setup_dual(app)
    _prepare_photos(app, tmp_path, 2)
    fake = ResponsesBatch()
    monkeypatch.setattr(service.batch, "_provider", lambda *args, **kwargs: fake)
    service.configure({"analysis.openai_backfill_mode": "batch", "analysis.openai_batch_consent": True}, actor)
    job_id = service.ensure()["job_id"]
    batch_id = service.batch.batches.list()[0]["id"]
    frozen = json.loads(service.jobs.get(job_id)["analysis_spec_json"])
    assert frozen["provider_route"][0]["complementary_lane"] == "openai_backfill"
    service.batch.poll_due()
    assert service.batch.import_batch(batch_id)["success"] == 2
    service.batch.import_batch(batch_id)
    assert service.batch.batches.get(batch_id)["status"] == "completed"
    assert fake.batch_counter == 1


def test_openai_enqueue_rechecks_all_accepted_photos_in_one_population_query(app, monkeypatch):
    from contextlib import contextmanager
    service, _ = setup_dual(app)
    _photo(app, "bounded-openai-first")
    _photo(app, "bounded-openai-second")
    database = service.repository.database
    original_session = database.session
    statements = []
    @contextmanager
    def traced_session(*args, **kwargs):
        with original_session(*args, **kwargs) as connection:
            connection.set_trace_callback(statements.append)
            yield connection
    monkeypatch.setattr(database, "session", traced_session)
    job_id = service.ensure()["job_id"]
    assert service.jobs.get(job_id)["total_items"] == 2
    population_queries = [sql for sql in statements if sql.lstrip().startswith("WITH population AS")]
    assert len(population_queries) == 2  # One candidate page, one transactional batch recheck.


@pytest.mark.parametrize("pause_kind", ["manual", "cycle"])
def test_generic_resume_explains_lane_control_without_false_success(app, pause_kind):
    service, _ = setup_dual(app)
    _photo(app, "resume-lane")
    job_id = service.ensure()["job_id"]
    app.extensions["inktime_job_service"].pause(job_id)
    with service.repository.database.transaction() as connection:
        connection.execute("UPDATE openai_backfill_control SET pause_kind=? WHERE id=1", (pause_kind,))
    with pytest.raises(ValueError, match="補齊模型資訊"):
        app.extensions["inktime_job_service"].resume(job_id)
    assert service.jobs.get(job_id)["status"] == "paused"
    assert service.repository.control()["pause_kind"] == pause_kind


def test_saved_settings_report_budget_activation_pause_in_success_response(app, client):
    service, actor = setup_dual(app)
    service.configure({"analysis.openai_backfill_enabled": False}, actor)
    record_cost(app, 20)
    login(client)
    response = client.post("/api/v1/analysis/complementary/settings",
                           json={"analysis.openai_backfill_enabled": True}, headers={"X-CSRF-Token": csrf(client)})
    data = response.get_json()
    assert response.status_code == 200 and data["settings_saved"]
    assert data["activation_state"] == "paused" and data["control"]["pause_kind"] == "cycle"
    assert data["settings"]["analysis.openai_backfill_enabled"] is True


def test_automatic_batch_can_keep_only_the_shared_prefilter_candidates(app, tmp_path, monkeypatch):
    service, actor = setup_dual(app, **{"analysis.openai_backfill_chunk": 3})
    photo_ids = _prepare_photos(app, tmp_path, 3)
    fake = ResponsesBatch()
    monkeypatch.setattr(service.batch, "_provider", lambda *args, **kwargs: fake)
    original = service.analysis.prefilter_snapshot
    monkeypatch.setattr(service.analysis, "prefilter_snapshot", lambda photo, **kwargs:
        {**original(photo, **kwargs), "excluded": True} if photo["id"] == photo_ids[0] else original(photo, **kwargs))
    service.configure({"analysis.openai_backfill_mode": "batch", "analysis.openai_batch_consent": True}, actor)
    result = service.ensure()
    assert result["reason"] == "batch_submitted"
    assert service.jobs.get(result["job_id"])["total_items"] == 2


def test_invalid_key_pauses_the_lane_until_manual_review(app, monkeypatch):
    service, _ = setup_dual(app)
    _photo(app, "invalid-key")
    job_id = service.ensure()["job_id"]
    def reject(**kwargs):
        raise ProviderHTTPError("invalid key", "AUTH_REQUIRED", http_status=401)
    monkeypatch.setattr(service.analysis, "analyze_photo", reject)
    with pytest.raises(ProviderHTTPError):
        service.analyze_item(photo_id="invalid-key", job_id=job_id)
    assert service.repository.control()["pause_kind"] == "review"
    assert service.ensure()["job_id"] is None


def test_switching_from_old_free_backfill_preserves_history_without_holding_unpaid_photos(app):
    service, actor = setup_dual(app)
    service.settings.update("analysis.complementary_enabled", False, changed_by=actor, source_ip="test")
    old = app.extensions["inktime_analysis_backfill_service"]
    old.configure({"model": "openrouter/free", "api_key": "mock-old-free", "concurrency": 2, "rpm": 20}, actor)
    old.set_enabled(True, actor)
    _photo(app, "old-free-queued")
    old_job = old.ensure()["job_id"]
    service.settings.update("analysis.complementary_enabled", True, changed_by=actor, source_ip="test")
    assert old.ensure()["reason"] == "free_quota_reserved_for_tomorrow"
    assert old.jobs.list_items(old_job)[0]["error_code"] == "DAILY-DEFERRED"
    new_job = service.ensure()["job_id"]
    assert service.jobs.list_items(new_job)[0]["photo_id"] == "old-free-queued"
