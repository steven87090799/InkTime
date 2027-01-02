from __future__ import annotations

from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path

from PIL import Image
import pytest

from inktime.app.web.datetime_display import format_display_datetime
from inktime.app.repositories.settings import SETTING_DEFINITIONS
from inktime.app.workers.runner import WorkerRunner
from tests.conftest import create_admin, csrf, login
from tests.integration.test_jobs import add_photos
from tests.unit.test_analysis_schema import valid_result


@pytest.mark.parametrize("value,zone,expected", [
    ("2026-10-17T18:26:01.815629+00:00", "Asia/Taipei", "2026/10/18 02:26:01"),
    ("2026-10-22T19:13:41.802144+00:00", "Asia/Taipei", "2026/10/23 03:13:41"),
    ("2026-01-01T00:30:00Z", "America/Los_Angeles", "2025/12/31 16:30:00"),
    ("2026-07-01T00:30:00Z", "America/Los_Angeles", "2026/06/30 17:30:00"),
    ("2026-10-22T23:59:00", "Asia/Taipei", "2026/10/23 07:59:00"),
    ("2026-10-22", "Asia/Taipei", "2026/10/22"),
    ("not-a-date", "Asia/Taipei", "not-a-date"),
    (None, "Asia/Taipei", "—"),
])
def test_ui_time_conversion_respects_offsets_dst_and_unzoned_photo_dates(value, zone, expected):
    assert format_display_datetime(value, zone) == expected
    assert format_display_datetime("2026-10-22T23:59:00", zone, naive_is_utc=False) == "2026/10/22 23:59:00"


def test_error_dates_render_as_configured_local_time_without_changing_storage(client, app):
    create_admin(app)
    login(client)
    raw = "2026-10-17T18:26:01.815629+00:00"
    with app.extensions["inktime_database"].session() as c:
        c.execute("INSERT INTO job_errors(component,error_code,fingerprint,severity,message,first_seen_at,last_seen_at) "
                  "VALUES ('fixture','DATE-FIXTURE','date-fixture','warning','fixture',?,?)", (raw, raw))
    body = client.get("/errors").get_data(as_text=True)
    assert "2026/10/18 02:26:01" in body
    assert 'data-display-timezone="Asia/Taipei"' in body
    assert '/static/datetime-display.js' in body
    with app.extensions["inktime_database"].session() as c:
        assert c.execute("SELECT first_seen_at FROM job_errors WHERE fingerprint='date-fixture'").fetchone()[0] == raw


def test_excluded_photo_filters_stay_available_across_pages(client, app):
    create_admin(app)
    login(client)
    ids = add_photos(app, 201)
    with app.extensions["inktime_database"].transaction() as connection:
        connection.execute(
            "UPDATE photos SET eligible=0,exclusion_status='auto_excluded',rejected_at='2026-01-02',reject_reason='low_quality'"
        )
        connection.execute(
            "UPDATE photos SET rejected_at='2026-01-01',reject_reason='screenshot' WHERE id=?", (ids[-1],),
        )
    first = client.get("/photos/excluded")
    assert first.status_code == 200
    assert b'value="screenshot"' in first.data
    assert f'data-photo-id="{ids[-1]}"'.encode() not in first.data
    second = client.get("/photos/excluded?page=2")
    assert second.status_code == 200
    assert f'data-photo-id="{ids[-1]}"'.encode() in second.data
    assert b'value="low_quality"' in second.data
    filtered = client.get("/photos/excluded?reason=screenshot")
    assert f'data-photo-id="{ids[-1]}"'.encode() in filtered.data
    assert filtered.data.count(b"data-photo-id=") == 1


def test_primary_management_pages_render(client, app):
    create_admin(app)
    login(client)
    for path in (
        "/dashboard",
        "/photos",
        "/review/photos",
        "/jobs",
        "/providers",
        "/analysis/batches",
        "/scoring",
        "/costs",
        "/simulator",
        "/virtual-display",
        "/rendering",
        "/devices",
        "/energy",
        "/maintenance",
        "/settings",
        "/help/controls",
        "/diagnostics",
        "/errors",
        "/backups",
        "/decision-traces",
        "/feedback",
        "/shadow",
        "/device-queues",
        "/retention",
        "/rollouts",
    ):
        response = client.get(path)
        assert response.status_code == 200, path
        body = response.get_data(as_text=True)
        assert "zh-Hant-TW" in body
        if path != "/virtual-display":
            assert 'class="page-guide"' in body
            assert "小提示與使用說明" in body

    virtual_display = client.get("/virtual-display").get_data(as_text=True)
    assert 'class="receiver-guide"' in virtual_display
    assert "虛擬墨水屏怎麼使用" in virtual_display

    simulator = client.get("/simulator").get_data(as_text=True)
    for expected_control in ("舊微雪算法", "新算法", "A/B 預覽", "傳送到墨水屏測試"):
        assert expected_control in simulator
    settings = client.get("/settings").get_data(as_text=True)
    assert "Good Display 原廠相容" in settings
    assert "照片平滑（減少色塊／雜點）" in settings
    for active_caption_setting in (
        "analysis.side_caption_min_chars",
        "analysis.side_caption_max_chars",
        "analysis.side_caption_custom_rules",
    ):
        assert active_caption_setting in settings
    for retired_caption_setting in (
        "analysis.advanced_caption_enabled",
        "analysis.caption_variants_enabled",
        "analysis.copy_humor_level",
        "analysis.copy_poetic_level",
        "analysis.copy_banned_words",
    ):
        assert retired_caption_setting not in settings

    rendering = client.get("/rendering").get_data(as_text=True)
    assert 'id="release-action-status"' in rendering
    assert "確認正式發布" in rendering
    assert "inktimeSetStatus('#release-action-status',d.message||'回滾失敗'" in rendering

    providers = client.get("/providers").get_data(as_text=True)
    assert 'id="provider-action-status"' in providers
    assert "alert(" not in providers
    assert "尚未設定 Provider。" in providers
    assert "模型選擇" in providers
    assert 'name="model_mode"' in providers
    assert 'class="provider-dialog"' in providers
    assert "OpenRouter（多模型路由；支援免費路由與路由規則）" in providers
    assert "停用（保留設定，但不會被新工作選用）" in providers
    assert "流量限制與可靠性" in providers
    assert "支援嚴格 JSON Schema" in providers

    jobs = client.get("/jobs").get_data(as_text=True)
    assert 'type="submit" class="primary">確認建立' in jobs
    assert "limit:'nullable-integer'" in jobs
    assert "budget:'float'" in jobs
    assert "if(body.limit===null)delete body.limit;" in jobs


def test_configured_provider_exposes_model_picker_and_current_model(client, app):
    actor = create_admin(app)
    login(client)
    provider_id = app.extensions["inktime_provider_repository"].save(
        {
            "name": "CI model picker",
            "kind": "openai_compatible",
            "base_url": "https://provider.invalid/v1",
            "model": "fixture-vision",
            "enabled": False,
        },
        user_id=actor,
    )

    response = client.get("/providers")
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert f'class="primary model-provider" data-id="{provider_id}">選擇模型</button>' in body
    assert "fixture-vision" in body
    assert 'name="model_mode"' in body


def test_login_replaces_page_guide_with_safe_version_and_status_summary(client, app):
    create_admin(app)

    body = client.get("/login").get_data(as_text=True)

    assert "登入提示" not in body
    assert 'class="page-guide"' not in body
    assert "目前服務狀態" in body
    assert "InkTime 版本" in body
    assert "部署版本" in body
    assert "執行環境" in body
    assert "資料庫" in body


def test_dashboard_renders_one_page_setup_overview_with_direct_actions(client, app):
    create_admin(app)
    login(client)

    body = client.get("/dashboard").get_data(as_text=True)

    assert 'id="setup-overview"' in body
    assert "完整設定導覽" in body
    for group in ("必須完成的設定", "非必要但建議查看", "依照需求調整"):
        assert f'aria-label="{group}"' in body
    assert "重裝沿用原本 /data 與 /photos 掛載" in body
    assert "橫向雙直圖、直向雙橫圖各有一句話與較小日期" in body
    assert 'role="progressbar"' in body
    assert "第 1 級" in body
    assert 'href="#setup-overview"' in body
    assert "狀態等級由低到高：正常、提示、警告、錯誤、嚴重" not in body
    for title in (
        "照片來源與掃描",
        "分析方式",
        "Vision Provider 與模型",
        "用量限制與預算保護",
        "電子紙裝置",
        "自動排程",
        "備份與保留",
    ):
        assert title in body
    for action_url in (
        "/photos",
        "/settings?search=分析執行模式",
        "/providers",
        "/settings?search=預算",
        "/devices",
        "/schedules",
        "/backups",
    ):
        assert f'href="{action_url}"' in body


def test_setup_checklist_requires_paid_configuration_only_in_ai_modes(app):
    from inktime.app.api.dashboard import _setup_overview

    settings = app.extensions["inktime_settings_repository"]
    database = app.extensions["inktime_database"]
    for mode, required in (("local_only", False), ("automatic_ai", True), ("local_with_manual_ai", True)):
        settings.update("analysis.execution_mode", mode, changed_by="test", source_ip="127.0.0.1")
        with app.app_context(), database.session() as connection:
            overview = _setup_overview(connection)
        steps = {step["title"]: step for step in overview["steps"]}
        for title in ("Vision Provider 與模型", "用量限制與預算保護", "送出前排除與人工複核"):
            assert steps[title]["required"] is required
            assert steps[title]["group"] == ("required" if required else "recommended")
        assert steps["備份與保留"]["required"] is True
        assert overview["total"] == sum(step["required"] for step in overview["steps"])
        assert overview["missing"] == sum(step["required"] and not step["complete"] for step in overview["steps"])


def test_control_glossary_lists_every_setting_options_actions_and_jumps(client, app):
    create_admin(app)
    login(client)

    body = client.get("/help/controls").get_data(as_text=True)

    assert "功能與設定說明大全" in body
    assert 'id="glossary-search"' in body
    assert 'id="glossary-kind-filter"' in body
    assert "automatic_ai" in body
    assert "自動 AI 分析" in body
    assert "送入 AI／批次送入 AI" in body
    assert "操作後的影響" in body
    assert "秘密值只顯示設定狀態" in body
    for key in SETTING_DEFINITIONS:
        assert f'id="setting-{key.replace(".", "-")}"' in body

    settings = client.get("/settings").get_data(as_text=True)
    assert 'href="/help/controls"' in settings
    assert 'id="setting-analysis-execution_mode"' in settings
    assert 'href="/help/controls#setting-analysis-execution_mode"' in settings
    assert "完全停用（不建立任何照片分析流程；既有結果仍保留）" in settings
    assert "僅使用本機選片（只做本機特徵與品質判斷；不使用 Provider、不產生模型費用）" in settings
    assert "本機選片＋手動 AI（平時只做本機分析；只有手動送入 AI 時才呼叫模型）" in settings
    assert "自動 AI 分析（排程與新工作可自動使用已啟用的 Provider；可能產生 Token 與費用）" in settings

def test_shared_confirmation_dialog_resets_and_normalizes_cancel_state(client, app):
    create_admin(app)
    login(client)

    body = client.get("/dashboard").get_data(as_text=True)

    reset = body.index("dialog.returnValue = '';")
    cancel_listener = body.index("dialog.addEventListener('cancel', cancelled);")
    shown = body.index("dialog.showModal();", cancel_listener)
    assert reset < cancel_listener < shown
    assert "const cancelled = () => { dialog.returnValue = 'cancel'; };" in body
    assert "dialog.removeEventListener('cancel', cancelled);" in body
    assert "dialog.returnValue === 'confirm'" in body

def test_shared_preview_retry_and_typed_job_contracts_are_rendered(client, app):
    app.extensions["inktime_settings_repository"].update(
        "analysis.execution_mode", "local_only", changed_by="test", source_ip="test"
    )
    create_admin(app)
    login(client)

    base = client.get("/dashboard").get_data(as_text=True)
    jobs = client.get("/jobs").get_data(as_text=True)
    rendering = client.get("/rendering").get_data(as_text=True)

    assert "window.inktimeFetchPreview" in base
    assert "response.headers.get('Retry-After')" in base
    assert "預覽請求過於頻繁，請稍後再試" in base
    assert "signal?.addEventListener('abort', cancel" in base
    assert "if(body.limit===null)delete body.limit" in jobs
    assert "pending_total??0" in jobs
    assert "limited_to??0" in jobs
    assert "目前分析執行模式是「僅使用本機選片」" in jobs
    assert '/settings?search=分析執行模式' in jobs
    assert "目前沒有已啟用且設定完整的 Vision Provider" not in jobs
    assert "AI 尚未完成啟用" in jobs
    assert "必要項目 1 / 3" in jobs
    assert "完成下列全部必要項目後" in jobs
    assert "靜態設定就緒" in jobs

    providers = client.get("/providers").get_data(as_text=True)
    assert "AI 尚未完成啟用" in providers
    assert "實際連線驗收不等於靜態設定就緒" in providers
    assert "window.inktimeFetchPreview(statusUrl" in rendering
    assert "window.inktimeFetchPreview(result.preview_url" in rendering

def test_job_detail_live_status_exposes_items_and_only_valid_actions(client, app):
    administrator_id = create_admin(app)
    login(client)
    repository = app.extensions["inktime_job_repository"]
    job_id = repository.create_maintenance(
        kind="scan",
        name="即時狀態測試",
        settings={"root_path": "/photos"},
        created_by=administrator_id,
    )
    item_id = str(repository.list_items(job_id)[0]["id"])

    page = client.get(f"/jobs/{job_id}")
    body = page.get_data(as_text=True)
    assert page.status_code == 200
    assert 'id="scan-results"' in body
    assert "狀態每 3 秒自動更新" in body
    assert 'id="job-status-summary"' in body
    assert 'id="job-progress"' in body
    assert 'data-action="retry-failed-current"' not in body
    assert 'data-action="start"' in body
    assert 'data-action="pause" disabled' in body

    status = client.get(f"/api/v1/jobs/{job_id}")
    assert status.status_code == 200
    assert status.json["available_actions"] == ["start", "cancel"]
    assert status.json["view"]["status_label"] == "等待啟動"
    assert status.json["items"] == [
        {
            "id": item_id,
            "photo_id": None,
            "status": "pending",
            "stage": "queued",
            "attempts": 0,
            "error_code": None,
            "error_message": None,
            "explanation_title": "等待 Worker",
            "explanation_detail": "此照片仍在 Queue，尚未送進模型。",
            "explanation_tone": "neutral",
        }
    ]


def test_scan_detail_distinguishes_files_from_single_worker_item(client, app):
    administrator_id = create_admin(app)
    login(client)
    repository = app.extensions["inktime_job_repository"]
    job_id = repository.create_maintenance(kind="scan", name="掃描檔案統計", settings={}, created_by=administrator_id)
    with app.extensions["inktime_database"].transaction() as connection:
        connection.execute("UPDATE job_items SET status='running',worker_id='ui-fixture' WHERE job_id=?", (job_id,))
    item_id = str(repository.list_items(job_id)[0]["id"])
    assert repository.complete_item(job_id, item_id, {
        "scan_id": "scan-fixture", "processed": 205, "new": 205, "skipped": 2,
        "failed": 1, "excluded_videos": 1, "unsupported_raw": 0, "unsupported_images": 0,
    }, worker_id="ui-fixture")
    page = client.get(f"/jobs/{job_id}")
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    assert 'id="scan-processed">205</dd>' in body
    assert 'id="scan-failed">1</dd>' in body
    assert 'href="/api/v1/scans/scan-fixture"' in body
    assert 'data-action="retry-failed-current"' not in body


def test_job_detail_paginates_all_photo_items_without_polling_back_to_page_one(client, app):
    administrator_id = create_admin(app)
    login(client)
    photo_ids = add_photos(app, 101)
    job_id = app.extensions["inktime_job_service"].create_analysis_job(
        name="大量照片分頁",
        strategy="local",
        settings={},
        created_by=administrator_id,
        budget_limit=None,
        photo_ids=photo_ids,
    )

    page = client.get(f"/jobs/{job_id}?page=2")
    api = client.get(f"/api/v1/jobs/{job_id}?page=2")

    body = page.get_data(as_text=True)
    assert page.status_code == 200
    assert "目前顯示 101–101／總共 101 項" in body
    assert "第 2 / 2 頁" in body
    assert f"/api/v1/jobs/{job_id}?page=2" in body
    assert api.status_code == 200
    assert api.json["page"] == 2
    assert api.json["total_pages"] == 2
    assert len(api.json["items"]) == 1


def test_retry_failed_control_restarts_the_job_in_one_action(client, app):
    administrator_id = create_admin(app)
    login(client)
    repository = app.extensions["inktime_job_repository"]
    job_id = repository.create_maintenance(
        kind="scan",
        name="重跑測試",
        settings={"root_path": "/photos"},
        created_by=administrator_id,
    )
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            "UPDATE jobs SET status='completed_with_errors',failed_items=1 WHERE id=?",
            (job_id,),
        )
        connection.execute(
            "UPDATE job_items SET status='failed',error_code='SCAN-TEST' WHERE job_id=?",
            (job_id,),
        )

    response = client.post(
        f"/api/v1/jobs/{job_id}/retry-failed",
        headers={"X-CSRF-Token": csrf(client)},
    )

    assert response.status_code == 200
    assert response.json["affected"] == 1
    assert repository.get(job_id)["status"] == "running"
    assert repository.list_items(job_id)[0]["status"] == "pending"


def test_retry_failed_control_reports_analysis_reservation_conflict(client, app):
    administrator_id = create_admin(app)
    login(client)
    repository = app.extensions["inktime_job_repository"]
    photo_ids = add_photos(app, 1)
    job_id = repository.create(
        name="failed analysis", strategy="single", settings={},
        created_by=administrator_id, photo_ids=photo_ids,
    )
    with app.extensions["inktime_database"].session() as connection:
        connection.execute("UPDATE jobs SET status='completed_with_errors',failed_items=1 WHERE id=?", (job_id,))
        connection.execute("UPDATE job_items SET status='failed' WHERE job_id=?", (job_id,))
    owner = repository.create(
        kind="analysis_batch", name="Batch owner", strategy="single", settings={},
        created_by=administrator_id, photo_ids=photo_ids,
    )
    response = client.post(
        f"/api/v1/jobs/{job_id}/retry-failed", headers={"X-CSRF-Token": csrf(client)},
    )
    assert response.status_code == 409
    assert response.json["error_code"] == "ANALYSIS-RESERVATION-CONFLICT"
    assert repository.get(job_id)["status"] == "completed_with_errors"
    assert repository.list_items(job_id)[0]["status"] == "failed"
    assert repository.get(owner)["status"] == "pending"


def test_current_model_retry_creates_only_failed_photo_rescue_job(client, app):
    administrator_id = create_admin(app)
    login(client)
    provider_repository = app.extensions["inktime_provider_repository"]
    provider_repository.save(
        {
            "name": "current rescue provider",
            "kind": "openai_compatible",
            "base_url": "https://provider.invalid/v1",
            "api_key": "fixture-secret",
            "model": "new-vision-model",
            "enabled": True,
            "priority": 10,
        },
        user_id=administrator_id,
    )
    repository = app.extensions["inktime_job_repository"]
    photo_ids = add_photos(app, 3)
    with app.extensions["inktime_database"].transaction() as connection:
        connection.execute("UPDATE photos SET sha256=lower(hex(randomblob(32)))")
    original_id = repository.create(
        name="old frozen route",
        strategy="single",
        settings={"force_ai": True},
        created_by=administrator_id,
        photo_ids=photo_ids,
        analysis_fingerprint="old-fingerprint",
        analysis_spec={"strategy": "single", "provider_route": [{"model": "old-model"}]},
    )
    items = repository.list_items(original_id)
    failed_photo_id = str(items[-1]["photo_id"])
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            "UPDATE jobs SET status='completed_with_errors',completed_items=2,failed_items=1 WHERE id=?",
            (original_id,),
        )
        connection.execute(
            "UPDATE job_items SET status='completed',stage='single' WHERE job_id=? AND photo_id<>?",
            (original_id, failed_photo_id),
        )
        connection.execute(
            "UPDATE job_items SET status='failed',stage='single',error_code='CONFIG_INVALID' "
            "WHERE job_id=? AND photo_id=?",
            (original_id, failed_photo_id),
        )

    page = client.get(f"/jobs/{original_id}")
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    assert "沿用原模型重跑失敗項目" in body
    assert "改用目前模型重試失敗照片" in body
    assert 'data-action="retry-failed-current"' in body

    endpoint = f"/api/v1/jobs/{original_id}/retry-failed-current"
    headers = {"X-CSRF-Token": csrf(client)}
    rejected = client.post(endpoint, json={}, headers=headers)
    assert rejected.status_code == 400
    assert rejected.json["error_code"] == "VLM-RECOMPUTE-CONFIRM"

    with app.extensions["inktime_database"].transaction() as connection:
        digest = connection.execute("SELECT sha256 FROM photos WHERE id=?", (failed_photo_id,)).fetchone()[0]
        connection.execute("UPDATE photos SET sha256=? WHERE id=?", ("a" * 64, failed_photo_id))
    assert client.post(endpoint, json={"accept_additional_cost": True}, headers=headers).status_code == 409
    with app.extensions["inktime_database"].transaction() as connection:
        connection.execute("UPDATE photos SET sha256=? WHERE id=?", (digest, failed_photo_id))
        assert connection.execute("SELECT count(*) FROM jobs WHERE kind='analysis'").fetchone()[0] == 1
    response = client.post(endpoint, json={"accept_additional_cost": True}, headers=headers)
    assert response.status_code == 201
    assert response.json["affected"] == 1
    rescue_id = response.json["id"]
    rescue = repository.get(rescue_id)
    rescue_items = repository.list_items(rescue_id)
    rescue_plan = json.loads(rescue["analysis_spec_json"])
    rescue_settings = json.loads(rescue["settings_json"])
    assert rescue["status"] == "running"
    assert rescue["total_items"] == 1
    assert [str(item["photo_id"]) for item in rescue_items] == [failed_photo_id]
    assert rescue_plan["provider_route"][0]["model"] == "new-vision-model"
    assert rescue_settings["parent_job_id"] == original_id
    assert rescue_settings["source"] == "retry-failed-current-route"
    assert repository.get(original_id)["status"] == "completed_with_errors"
    assert [item["status"] for item in repository.list_items(original_id)].count("completed") == 2

    replay = client.post(endpoint, json={"accept_additional_cost": True}, headers=headers)
    assert replay.status_code == 200
    assert replay.json["id"] == rescue_id
    with app.extensions["inktime_database"].session() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE settings_json LIKE ?",
            (f'%"parent_job_id": "{original_id}"%',),
        ).fetchone()[0] == 1


def test_simulator_aborts_browser_polling_when_leaving_page(client, app):
    create_admin(app)
    login(client)
    body = client.get("/simulator").get_data(as_text=True)

    # Changing controls must drain accepted server work, not abandon it and
    # consume another slot. The E2E compare regression exercises that flow;
    # this contract keeps browser-side cancellation on navigation.
    unload = body.split("window.addEventListener('beforeunload'", 1)[1].splitlines()[0]
    assert "compareController.abort()" in unload
    assert "clearTimeout(compareTimer)" in unload
    assert "waitForJob(created,{signal:controller.signal})" in body
    assert "window.inktimeFetchPreview(created.status_url,{signal})" in body
    assert "await abortableDelay(750,signal)" in body


def test_device_runtime_summary_exposes_persisted_versions_and_unknowns_as_null(client, app):
    create_admin(app)
    login(client)
    device_id, _token = app.extensions["inktime_device_repository"].create(
        "Runtime Summary",
        delivery_mode="inktime_offline_schedule",
        offline_prefetch_allowed=True,
        schedule_times=["08:00", "20:00"],
        sync_strategy="fixed_daily",
        sync_time="07:30",
    )
    response = client.get(f"/api/v1/devices/{device_id}/runtime-summary")
    assert response.status_code == 200
    body = response.get_json()
    assert body["desired_config_version"] == 1
    assert body["applied_config_version"] == 0
    assert body["desired_offline_schedule_version"] == 1
    assert body["applied_offline_schedule_version"] == 0
    assert body["today_timeline"] == []
    assert body["next_display_slot"] is None
    assert body["active_schedule"] is None
    assert body["staged_schedule"] is None
    assert body["last_known"]["firmware_version"] is None
    assert body["fallback_recovery"] is None


def test_device_runtime_summary_polling_aborts_a_hung_request(client, app):
    create_admin(app)
    login(client)
    response = client.get("/devices")
    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "const requestTimeout=setTimeout(()=>controller.abort(),Math.max(0,deadline-Date.now()))" in body
    assert "clearTimeout(requestTimeout)" in body
    assert "runtimeSummaryControllers.forEach(controller=>controller.abort())" in body


def test_stock_photopainter_display_controls_are_scoped_and_server_side(client, app):
    create_admin(app)
    login(client)
    repository = app.extensions["inktime_device_repository"]
    hosted_id, _ = repository.create(
        "客廳相框",
        panel_profile="gdep073e01_6c",
        delivery_mode="stock_compat",
        stock_endpoint_host="10.23.45.67",
    )
    missing_host_id, _ = repository.create(
        "書房相框",
        panel_profile="safe_4c",
        delivery_mode="stock_compat",
    )
    legacy_id, _ = repository.create(
        "舊版相框",
        panel_profile="safe_4c",
        delivery_mode="legacy_online",
        stock_endpoint_host="192.168.1.51",
    )
    offline_id, _ = repository.create(
        "離線相框",
        panel_profile="safe_4c",
        delivery_mode="inktime_offline_schedule",
        offline_prefetch_allowed=True,
        schedule_times=["08:00"],
    )

    page = client.get("/devices")
    body = page.get_data(as_text=True)
    assert page.status_code == 200
    assert body.count('class="primary stock-display"') == 2
    assert f'data-stock-display-device="{hosted_id}"' in body
    assert f'data-stock-display-device="{missing_host_id}"' in body
    assert f'data-stock-display-device="{legacy_id}"' not in body
    assert f'data-stock-display-device="{offline_id}"' not in body
    assert "支援 24-slot 裝置最多 24 個" in body
    assert "Legacy／未知裝置最多 12 個" in body
    assert "Stock Host：10.23.45.67" in body
    assert 'data-stock-host="10.23.45.67"' in body
    assert 'placeholder="192.168.1.50"' in body
    assert 'id="device-dialog"' in body
    assert 'id="token-dialog"' not in body
    assert "Stock Host：未設定" in body
    assert 'disabled title="尚未設定 Stock LAN Host"' in body
    assert "尚未設定 Stock LAN Host" in body

    for expected in (
        "/api/v1/virtual-display/manifest?profile=",
        "/api/v1/devices/",
        "/stock-photopainter/display",
        "window.inktimeFetch",
        "最新 Release Manifest 不完整，已停止傳送。",
        "PhotoPainter 已接受圖片。請查看實體相框確認刷新結果。",
        "傳送中…",
        "dataset.pending",
    ):
        assert expected in body
    assert "/dataUP" not in body

    app.extensions["inktime_auth_repository"].create_user(
        "stock-viewer", "stock-viewer-password", "viewer"
    )
    viewer = app.test_client()
    login(viewer, "stock-viewer", "stock-viewer-password")
    viewer_body = viewer.get("/devices").get_data(as_text=True)
    assert "立即顯示最新 Release" not in viewer_body
    assert "data-stock-display-device" not in viewer_body
    assert "10.23.45.67" not in viewer_body
    assert "stock-display" not in viewer_body
    assert 'data-stock-host="10.23.45.67"' not in viewer_body
    assert "/stock-photopainter/display" not in viewer_body
    assert 'placeholder="192.168.1.50"' not in viewer_body
    assert 'id="device-dialog"' not in viewer_body
    assert 'id="token-dialog"' not in viewer_body
    assert "Stock PhotoPainter 模式" in viewer_body


def test_device_management_preserves_legacy_automatic_and_stock_controls(client, app):
    create_admin(app)
    login(client)
    repository = app.extensions["inktime_device_repository"]
    legacy_id, _ = repository.create("Legacy 相框", auth_mode="legacy_token")
    automatic_id, _ = repository.create("自製相框", auth_mode="automatic")
    stock_id, _ = repository.create(
        "Stock 相框",
        delivery_mode="stock_compat",
        stock_endpoint_host="10.23.45.67",
    )

    body = client.get("/devices").get_data(as_text=True)
    assert f'class="secondary regenerate" data-id="{legacy_id}"' not in body
    assert f'class="secondary regenerate" data-id="{automatic_id}"' not in body
    assert f'class="secondary regenerate" data-id="{stock_id}"' not in body
    assert f'class="secondary repair-device" data-id="{automatic_id}"' in body
    assert f'data-stock-display-device="{stock_id}"' in body
    assert 'id="device-dialog"' in body
    assert 'id="token-dialog"' not in body

    app.extensions["inktime_auth_repository"].create_user(
        "device-viewer", "device-viewer-password", "viewer"
    )
    viewer = app.test_client()
    login(viewer, "device-viewer", "device-viewer-password")
    viewer_body = viewer.get("/devices").get_data(as_text=True)
    assert "10.23.45.67" not in viewer_body
    assert "Stock Host：" not in viewer_body
    assert "stock-display" not in viewer_body
    assert "data-stock-display-device" not in viewer_body
    assert "data-stock-host" not in viewer_body
    assert "class=\"secondary regenerate\"" not in viewer_body
    assert "class=\"secondary repair-device\"" not in viewer_body
    assert 'id="device-dialog"' not in viewer_body
    assert 'id="token-dialog"' not in viewer_body
    assert "Stock PhotoPainter 模式" in viewer_body


def test_device_management_shows_offline_capability_without_secret_or_viewer_controls(client, app):
    create_admin(app)
    login(client)
    repository = app.extensions["inktime_device_repository"]
    repository.create("未知能力相框")
    repository.create(
        "確認 24-slot 相框",
        delivery_mode="inktime_offline_schedule",
        schedule_times=[f"{hour:02d}:00" for hour in range(24)],
        offline_schedule_max_slots=24,
    )
    ambiguous_id, ambiguous_token = repository.create(
        "隔離中的舊相框",
        delivery_mode="inktime_offline_schedule",
        schedule_times=[f"{hour:02d}:00" for hour in range(13)],
        offline_schedule_max_slots=24,
    )
    malformed_id, malformed_token = repository.create(
        "格式損壞的舊相框",
        delivery_mode="inktime_offline_schedule",
        schedule_times=["08:00"],
        offline_schedule_max_slots=24,
    )
    with app.extensions["inktime_database"].transaction() as connection:
        connection.execute(
            """
            UPDATE devices
            SET offline_schedule_max_slots=12,
                offline_schedule_capability_state='legacy_ambiguous',
                next_offline_prepare_at=NULL
            WHERE id=?
            """,
            (ambiguous_id,),
        )
        connection.execute(
            """
            UPDATE devices
            SET offline_schedule_max_slots=12,
                offline_schedule_capability_state='legacy_ambiguous',
                schedule_times_json='["08:00",',
                offline_schedule_json='{"legacy":"08:00"}',
                next_offline_prepare_at=NULL
            WHERE id=?
            """,
            (malformed_id,),
        )

    body = client.get("/devices").get_data(as_text=True)
    assert "尚未回報離線排程能力（保守上限 12 個時段）" in body
    assert "已確認支援 24 個離線時段（目前上限 24）" in body
    assert "離線排程能力尚未確認（保守上限 12 個時段）" in body
    assert "須重新配對確認裝置能力，一般同步無法解除。" in body
    assert ambiguous_token not in body
    assert malformed_token not in body
    assert 'data-offline-capability-state="legacy_ambiguous"' in body
    assert "deviceForm.dataset.scheduleSourceValid='false'" in body
    assert "const safeQuarantinedRemediation=" in body
    assert "if(!safeQuarantinedRemediation||deviceForm.dataset.scheduleSourceValid==='true'||scheduleEdited)" in body

    app.extensions["inktime_auth_repository"].create_user(
        "capability-viewer", "capability-viewer-password", "viewer"
    )
    viewer = app.test_client()
    login(viewer, "capability-viewer", "capability-viewer-password")
    viewer_body = viewer.get("/devices").get_data(as_text=True)
    assert "離線能力：" not in viewer_body
    assert "legacy_ambiguous" not in viewer_body
    assert "舊資料能力不明，已隔離" not in viewer_body
    assert ambiguous_token not in viewer_body
    assert malformed_token not in viewer_body
    assert "data-offline-capability-state" not in viewer_body
    assert 'id="device-dialog"' not in viewer_body


def test_batch_management_api_is_admin_only_and_strict_json(client, app):
    create_admin(app)
    login(client)
    assert client.get("/analysis/batches").status_code == 200
    assert client.post("/api/v1/analysis/batches/estimate", json={}).status_code == 403
    unknown = client.post(
        "/api/v1/analysis/batches/estimate",
        json={"scope": "sample", "unexpected": True},
        headers={"X-CSRF-Token": csrf(client)},
    )
    assert unknown.status_code == 400
    scalar = client.post(
        "/api/v1/analysis/batches/estimate",
        json=["sample"],
        headers={"X-CSRF-Token": csrf(client)},
    )
    assert scalar.status_code == 400

    app.extensions["inktime_auth_repository"].create_user("batch-viewer", "batch-viewer-password", "viewer")
    viewer = app.test_client()
    login(viewer, "batch-viewer", "batch-viewer-password")
    assert viewer.get("/analysis/batches").status_code == 200
    assert viewer.post("/api/v1/analysis/batches/estimate", json={}).status_code == 403


def test_batch_management_api_dispatches_lifecycle_actions(client, app, monkeypatch):
    create_admin(app)
    login(client)

    detail = {
        "id": "batch-ui",
        "job_id": None,
        "scope": "sample",
        "status": "completed",
        "model": "gpt-5.6-luna",
        "total_items": 1,
        "imported_items": 1,
        "failed_items": 0,
        "missing_items": 0,
        "stale_items": 0,
        "input_tokens": 10,
        "cached_tokens": 0,
        "output_tokens": 2,
        "reasoning_tokens": 0,
        "actual_cost": 0.01,
        "average_cost": 0.01,
        "cost_complete": True,
        "known_cost": 0.01,
        "unknown_cost_items": 0,
        "per_thousand_cost": 10.0,
        "eligible_missing_count": 1,
        "full_library_estimated_cost": 0.01,
        "schema_success_rate": 100.0,
        "actual_jsonl_bytes": 10,
        "cleanup_status": "completed",
        "peak_rss_bytes": 100,
        "candidate_snapshot_json": "[]",
        "shard_sizes": [],
        "items": [],
    }

    class FakeBatchService:
        def estimate(self, **kwargs):
            return {"candidate_count": 1, **kwargs}

        def submit(self, **kwargs):
            return {"batch_ids": ["batch-ui"], **kwargs}

        def get_detail(self, _batch_id, *, item_page=1, shard_page=1, include_raw=True):
            return {**detail, "item_page": item_page, "has_more_items": False,
                    "shard_page": shard_page, "has_more_shards": False, "shard_total": 1}

        def cancel(self, batch_id):
            return {"batch_id": batch_id, "status": "cancelled"}

        def retry_failed(self, batch_id, **kwargs):
            return {"batch_id": batch_id, "retry": True, **kwargs}

        def retry_cleanup(self, batch_id):
            return {"status": "cleanup_pending", "job_id": f"cleanup-{batch_id}"}

        def recover_submission(self, batch_id, remote_batch_id):
            return {"batch_id": batch_id, "remote_batch_id": remote_batch_id, "status": "validating"}

    monkeypatch.setitem(app.extensions, "inktime_batch_analysis_service", FakeBatchService())
    headers = {"X-CSRF-Token": csrf(client)}
    estimate = client.post(
        "/api/v1/analysis/batches/estimate",
        json={"scope": "sample", "budget_limit": 12.5},
        headers=headers,
    )
    assert estimate.status_code == 200
    assert "budget_limit" not in estimate.get_json()
    created = client.post("/api/v1/analysis/batches", json={"scope": "sample"}, headers=headers)
    assert created.status_code == 201
    assert client.get("/api/v1/analysis/batches").status_code == 200
    assert client.get("/api/v1/analysis/batches/batch-ui").status_code == 200
    assert client.get("/analysis/batches/batch-ui").status_code == 200
    assert (
        client.post("/api/v1/analysis/batches/batch-ui/cancel", json={}, headers=headers).status_code == 200
    )
    assert (
        client.post("/api/v1/analysis/batches/batch-ui/retry-failed", json={}, headers=headers).status_code
        == 200
    )
    cleanup = client.post("/api/v1/analysis/batches/batch-ui/retry-cleanup", json={}, headers=headers)
    assert cleanup.status_code == 200
    assert cleanup.json["job_id"] == "cleanup-batch-ui"
    recovered = client.post(
        "/api/v1/analysis/batches/batch-ui/recover-submission",
        json={"remote_batch_id": "batch-existing"},
        headers=headers,
    )
    assert recovered.status_code == 200
    assert recovered.json["remote_batch_id"] == "batch-existing"
    assert (
        client.post(
            "/api/v1/analysis/batches/batch-ui/recover-submission",
            json={"remote_batch_id": "batch-existing", "unexpected": True},
            headers=headers,
        ).status_code
        == 400
    )


def test_device_energy_dashboard_uses_automatic_telemetry_only(client, app):
    create_admin(app)
    login(client)
    repository = app.extensions["inktime_device_repository"]
    device_id, token = repository.create("客廳 PhotoPainter", panel_profile="gdep073e01_6c")
    status = client.post(
        "/api/device/v1/status",
        json={
            "firmware_version": "2.4.0",
            "battery_percent": 82,
            "battery_percent_estimated": True,
            "battery_voltage": 4.08,
            "usb_power": False,
            "display_updated": True,
            "last_refresh_duration_ms": 25_000,
            "wake_duration_ms": 61_000,
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert status.status_code == 200

    removed_profile = client.patch(
        f"/api/v1/devices/{device_id}/energy-profile",
        json={"standby_current_ma": 0.12},
        headers={"X-CSRF-Token": csrf(client)},
    )
    assert removed_profile.status_code == 404

    page = client.get(f"/energy?device_id={device_id}&days=30")
    body = page.get_data(as_text=True)
    assert page.status_code == 200
    assert "裝置能源儀表板" in body
    assert "82.0%" in body
    management = client.get("/devices").get_data(as_text=True)
    assert 'class="device-battery">電量 82%（估算）' in management
    assert "25.0 秒" in body
    assert "61.0 秒" in body
    assert "能源模型參數" not in body
    assert "待機電流" not in body

    api = client.get(f"/api/v1/devices/{device_id}/energy?days=30")
    assert api.status_code == 200
    assert api.json["summary"]["wake"]["average_seconds"] == 61.0
    assert api.json["summary"]["sample_count"] == 1
    assert "modeled" not in api.json["summary"]
    assert "standby_current_ma" not in api.json["device"]
    assert "token_hash" not in api.json["device"]


def test_theme_toggle_is_available_before_and_after_login(client, app):
    setup_page = client.get("/setup").get_data(as_text=True)
    assert 'id="theme-toggle"' in setup_page
    assert "inktime-theme" in setup_page

    create_admin(app)
    login(client)
    dashboard = client.get("/dashboard").get_data(as_text=True)
    assert 'id="theme-toggle"' in dashboard
    assert "深色模式" in dashboard


def test_scoring_rules_create_a_new_locked_weight_version(client, app):
    create_admin(app)
    login(client)
    page = client.get("/scoring").get_data(as_text=True)
    assert 'textarea name="rules"' in page
    assert "平凡或不工整的抓拍也可以給高分" in page

    current = app.extensions["inktime_scoring_repository"].current()
    custom_rules = str(current["rules"]) + "\n- 家庭合照再額外提高回憶價值。"
    response = client.post(
        "/api/v1/scoring/profiles",
        json={
            "name": "家庭照片優先",
            "rules": custom_rules,
        },
        headers={"X-CSRF-Token": csrf(client)},
    )
    assert response.status_code == 201
    assert app.extensions["inktime_settings_repository"].get("analysis.scoring_rules") == custom_rules
    assert app.extensions["inktime_scoring_repository"].current()["name"] == "家庭照片優先"


def test_scoring_test_upload_is_normalized_and_not_persisted(client, app, monkeypatch):
    create_admin(app)
    login(client)
    observed = {}

    def fake_analyze(path, *, idempotency_key=None):
        observed["exists_during_analysis"] = path.exists()
        assert idempotency_key.startswith("idempotency:scoring-test:")
        return {"ranking_score": 88, "analysis": {"caption": "測試照片"}}

    monkeypatch.setattr(app.extensions["inktime_scoring_lab_service"], "analyze", fake_analyze)
    image = BytesIO()
    Image.new("RGB", (32, 32), "navy").save(image, "JPEG")
    image.seek(0)
    response = client.post(
        "/api/v1/scoring/test",
        data={"photo": (image, "sample.jpg")},
        headers={"X-CSRF-Token": csrf(client)},
        content_type="multipart/form-data",
    )
    assert response.status_code == 200
    assert response.json["ranking_score"] == 88
    assert observed["exists_during_analysis"] is True


def test_epaper_simulator_works_without_photo_database_or_model(client, app):
    create_admin(app)
    login(client)
    assert app.extensions["inktime_provider_repository"].list() == []
    image = BytesIO()
    Image.new("RGB", (32, 48), (42, 110, 180)).save(image, "PNG")
    image.seek(0)

    response = client.post(
        "/api/v1/rendering/simulate",
        data={
            "photo": (image, "standalone.png"),
            "profile": "safe_4c",
            "dither": "none",
            "fit": "contain",
            "strength": "0",
            "color_distance": "oklab",
        },
        headers={"X-CSRF-Token": csrf(client)},
        content_type="multipart/form-data",
    )

    assert response.status_code == 202
    created = response.get_json()
    WorkerRunner(app).run_once()
    status = client.get(created["status_url"])
    assert status.status_code == 200
    result = status.get_json()["result"]
    assert result["payload_bytes"] == 96000
    preview = client.get(result["preview"])
    assert preview.status_code == 200
    rendered = Image.open(BytesIO(preview.data))
    assert rendered.size == (480, 800)
    assert set(rendered.get_flattened_data()).issubset(
        {(0, 0, 0), (255, 255, 255), (220, 30, 30), (245, 190, 25)}
    )
    with app.extensions["inktime_database"].session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM photos").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM releases").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM api_usage").fetchone()[0] == 0


def test_epaper_simulator_rejects_unknown_profile(client, app):
    create_admin(app)
    login(client)
    image = BytesIO()
    Image.new("RGB", (8, 8), "white").save(image, "PNG")
    image.seek(0)
    response = client.post(
        "/api/v1/rendering/simulate",
        data={"photo": (image, "sample.png"), "profile": "not-a-panel"},
        headers={"X-CSRF-Token": csrf(client)},
        content_type="multipart/form-data",
    )
    assert response.status_code == 400
    assert response.json["error_code"] == "RENDER-004"


def test_virtual_display_receives_and_verifies_formal_release_payload(client, app):
    create_admin(app)
    login(client)
    manifest = app.extensions["inktime_release_publisher"].publish(
        [
            ("virtual-photo-1", Image.new("RGB", (480, 800), "gold")),
            ("virtual-photo-2", Image.new("RGB", (480, 800), "navy")),
        ],
        profile_key="safe_4c",
        dither="none",
        color_distance="rgb",
        dither_strength=0,
    )

    page = client.get("/virtual-display")
    body = page.get_data(as_text=True)
    assert page.status_code == 200
    assert "RECEIVE ONLY" in body
    assert "不觸發發布" in body
    assert 'id="previous-frame"' in body
    assert 'id="next-frame"' in body
    assert "抖動算法" in body
    assert 'type="file"' not in body

    response = client.get("/api/v1/virtual-display/manifest?profile=safe_4c")
    assert response.status_code == 200
    assert response.headers["X-InkTime-Receiver"] == "virtual-display"
    assert response.json["release_id"] == manifest["release_id"]
    assert response.json["receiver"]["mode"] == "read_only"
    assert len(response.json["files"]) == 2
    file_entry = response.json["files"][0]
    payload = client.get(response.json["download_base_url"] + file_entry["name"])
    assert payload.status_code == 200
    assert payload.mimetype == "application/octet-stream"
    assert len(payload.data) == 96_000
    assert payload.headers["X-InkTime-Payload-SHA256"] == file_entry["sha256"]
    second_entry = response.json["files"][1]
    second_payload = client.get(response.json["download_base_url"] + second_entry["name"])
    assert second_payload.status_code == 200
    assert second_payload.headers["X-InkTime-Payload-SHA256"] == second_entry["sha256"]

    missing = client.get(f"/api/v1/virtual-display/releases/{manifest['release_id']}/files/manifest.json")
    assert missing.status_code == 404


def test_builtin_traditional_chinese_fonts_preview_and_switch(client, app):
    create_admin(app)
    login(client)
    settings = app.extensions["inktime_settings_repository"]
    assert settings.get("render.font_path") == "builtin:iansui"

    page = client.get("/rendering")
    body = page.get_data(as_text=True)
    assert page.status_code == 200
    assert "芫荽 Iansui" in body
    assert "霞鶩文楷 TC" in body
    assert "手寫風格" in body
    assert "文青風格" in body
    assert "不會靜默改用" in body
    assert "2 個字型" in client.get("/diagnostics").get_data(as_text=True)

    preview = client.get("/api/v1/fonts/preview?reference=builtin%3Aiansui")
    assert preview.status_code == 200
    assert preview.mimetype == "image/png"
    assert Image.open(BytesIO(preview.data)).size == (760, 116)

    switched = client.post(
        "/api/v1/fonts/select",
        json={"reference": "builtin:lxgw-wenkai-tc"},
        headers={"X-CSRF-Token": csrf(client)},
    )
    assert switched.status_code == 200
    assert switched.json["status"] == "active"
    assert settings.get("render.font_path") == "builtin:lxgw-wenkai-tc"


def test_invalid_uploaded_font_never_replaces_current_font(client, app):
    create_admin(app)
    login(client)
    response = client.post(
        "/api/v1/fonts",
        data={"font": (BytesIO(b"not a real font"), "broken.ttf")},
        headers={"X-CSRF-Token": csrf(client)},
        content_type="multipart/form-data",
    )

    assert response.status_code == 422
    assert response.json["error_code"] == "IMG-002"
    assert app.extensions["inktime_settings_repository"].get("render.font_path") == "builtin:iansui"
    assert not (app.extensions["inktime_font_manager"].root / "broken.ttf").exists()


def test_font_upload_body_limit_precedes_multipart_parsing_and_keeps_file_gate(client, app, monkeypatch):
    from inktime.app.api import rendering
    create_admin(app)
    login(client)
    app.config["MAX_CONTENT_LENGTH"] = 1024
    monkeypatch.setattr(rendering, "MAX_FONT_BYTES", 4096)
    sizes = []

    def validate_fixture(path, **kwargs):
        sizes.append(path.stat().st_size)
        raise ValueError("fixture reached font validation")

    monkeypatch.setattr(app.extensions["inktime_font_manager"], "install", validate_fixture)
    headers = {"X-CSRF-Token": csrf(client)}
    accepted = client.post("/api/v1/fonts", data={"font": (BytesIO(bytes(4096)), "fixture.ttf")},
                           headers=headers, content_type="multipart/form-data")
    assert accepted.status_code == 422
    assert sizes == [4096]
    oversized = client.post("/api/v1/fonts", data={"font": (BytesIO(bytes(4097)), "fixture.ttf")},
                            headers=headers, content_type="multipart/form-data")
    assert oversized.status_code == 413
    assert sizes == [4096]
    assert app.config["MAX_CONTENT_LENGTH"] == 1024


def test_backup_is_integrity_checked_and_downloadable(client, app):
    create_admin(app)
    login(client)
    service = app.extensions["inktime_backup_service"]
    archive = service.create()
    manifest = service.validate(archive)
    assert "原始照片" in manifest["excludes"]
    response = client.get(f"/api/v1/backups/{archive.name}")
    assert response.status_code == 200
    assert response.mimetype == "application/zip"


def test_diagnostic_bundle_excludes_sensitive_categories(client, app):
    create_admin(app)
    login(client)
    response = client.get("/api/v1/diagnostics/bundle")
    assert response.status_code == 200
    body = response.get_data()
    for forbidden in (b"api_key", b"cookie", b"gps_lat", b"session.key"):
        assert forbidden not in body.lower()


def test_photo_manual_edit_is_audited(client, app):
    create_admin(app)
    login(client)
    photo_id = add_photos(app, 1)[0]
    result = valid_result()
    app.extensions["inktime_photo_repository"].save_analysis(
        photo_id, None, "single", "fixture", "fixture", result, json.dumps(result),
    )
    with app.extensions["inktime_database"].session() as connection:
        analysis_id = connection.execute("SELECT id FROM photo_analysis WHERE photo_id=?", (photo_id,)).fetchone()[0]
    response = client.patch(
        f"/api/v1/photos/{photo_id}",
        json={
            "analysis_id": analysis_id,
            "favorite": True,
            "captured_at": "2026-07-17T10:00:00",
            "types": ["家庭"],
            "side_caption": "值得收藏的一天",
        },
        headers={"X-CSRF-Token": csrf(client)},
    )
    assert response.status_code == 200
    with app.extensions["inktime_database"].session() as connection:
        photo = connection.execute(
            "SELECT favorite,captured_at FROM photos WHERE id=?", (photo_id,)
        ).fetchone()
        event = connection.execute("SELECT event FROM photo_events WHERE photo_id=? AND event='manual_update'", (photo_id,)).fetchone()
    assert tuple(photo) == (1, "2026-07-17T10:00:00")
    assert event["event"] == "manual_update"


def test_photo_console_shows_prefilter_metrics_scores_orientation_and_side_caption(client, app):
    create_admin(app)
    login(client)
    photo_id = add_photos(app, 1)[0]
    result = valid_result()
    app.extensions["inktime_photo_repository"].save_analysis(
        photo_id,
        None,
        "stage_one",
        "測試 Provider",
        "vision-model",
        result,
        json.dumps(result, ensure_ascii=False),
    )

    detail = client.get(f"/photos/{photo_id}")
    body = detail.get_data(as_text=True)
    assert detail.status_code == 200
    assert 'class="photo-overview-layout"' in body
    assert 'class="photo-analysis-grid"' in body
    assert 'class="photo-runtime-grid"' in body
    assert 'class="panel photo-history-panel"' in body
    assert 'class="photo-history-list"' in body
    assert "本機預篩選判斷" in body
    assert 'class="panel photo-prefilter-panel"' in body
    assert 'class="prefilter-rule-grid"' in body
    assert "檢查模式" in body
    assert "最終判斷" in body
    assert "疑似截圖（多重信號）" in body
    assert "目前門檻" in body
    assert "模糊分數" in body
    assert "過曝占比" in body
    assert "一般回看價值" in body
    assert "AI 選片分" in body and "排序組成" in body
    assert "AI 視覺" in body and "內容過濾檢查" in body
    assert "視覺方向" in body
    assert "產生的一句話（電子紙短文案）" in body
    assert result["side_caption"] in body
    assert "測試 Provider / vision-model" in body
    assert body.index('class="photo-overview-layout"') < body.index('class="photo-analysis-grid"')
    assert body.index('class="photo-analysis-grid"') < body.index('class="panel photo-prefilter-panel"')
    assert body.index('class="panel photo-prefilter-panel"') < body.index('class="photo-runtime-grid"')

    listing = client.get("/photos").get_data(as_text=True)
    assert result["side_caption"] in listing
    assert "搜尋路徑" in listing and "最低 AI 回看分" in listing
    assert "搜尋路徑或描述" not in listing


def test_photo_cards_show_total_score_and_e6_estimate(client, app):
    create_admin(app)
    login(client)
    analyzed_id, estimated_id = add_photos(app, 2)
    with app.extensions["inktime_database"].session() as connection:
        connection.execute("UPDATE photos SET e6_score=100,local_features_status='complete' WHERE id=?", (analyzed_id,))
        connection.execute("UPDATE photos SET e6_score=91.9 WHERE id=?", (estimated_id,))
    app.extensions["inktime_photo_repository"].save_analysis(
        analyzed_id,
        None,
        "stage_one",
        "測試 Provider",
        "vision-model",
        valid_result(),
        "{}",
        ranking_score=80,
    )
    with app.extensions["inktime_database"].session() as connection:
        raw_score = float(
            connection.execute(
                "SELECT final_ranking_score FROM photo_analysis WHERE photo_id=?",
                (analyzed_id,),
            ).fetchone()[0]
        )

    body = client.get("/photos").get_data(as_text=True)

    expected_selection = round(raw_score, 1)
    assert f"AI 選片分 {expected_selection}（AI 選片分）" in body
    assert "AI 語意評分：尚未分析 · AI 選片分：尚未產生" in body
    assert "E6 顯示適合度 91.9（暫估，未納入正式選片分）" in body


def test_photo_detail_shows_only_two_latest_analyses_and_compact_type_picker(client, app):
    create_admin(app)
    login(client)
    photo_id = add_photos(app, 1)[0]
    for index in range(3):
        result = valid_result(side_caption=f"第{index + 1}次分析短句保留")
        app.extensions["inktime_photo_repository"].save_analysis(
            photo_id,
            None,
            "local",
            "local",
            "local",
            result,
            "{}",
            ranking_score=50 + index,
        )

    body = client.get(f"/photos/{photo_id}").get_data(as_text=True)

    assert body.count('class="analysis-card"') == 2
    assert "顯示優先結果與最近記錄，共 2 / 3 筆" in body
    assert "有效 v6 安全與方向分析（v4 / v5 歷史仍可查閱）" in body
    assert "歷史模型結果保留供查閱" in body
    assert 'class="photo-orientation-actions"' in body
    assert 'class="secondary orientation-set orientation-clear"' in body
    assert 'class="photo-type-picker"' in body
    assert "第3次分析短句保留" in body
    assert "第2次分析短句保留" in body
    assert "第1次分析短句保留" not in body


def test_model_analysis_stays_preferred_after_newer_local_fallback(client, app):
    create_admin(app)
    login(client)
    photo_id = add_photos(app, 1)[0]
    repository = app.extensions["inktime_photo_repository"]
    model_result = valid_result(side_caption="模型短句保留完整內容")
    local_result = valid_result(side_caption="本機特徵尚未模型分析")
    repository.save_analysis(
        photo_id,
        None,
        "single",
        "測試 Vision Provider",
        "vision-model",
        model_result,
        "{}",
        ranking_score=88,
    )
    repository.save_analysis(
        photo_id,
        None,
        "local_fallback",
        "local",
        "local-quality-v3",
        local_result,
        "{}",
        ranking_score=20,
    )

    listing = client.get("/photos").get_data(as_text=True)
    detail = client.get(f"/photos/{photo_id}").get_data(as_text=True)

    assert "模型短句保留完整內容" in listing
    assert "本機特徵尚未模型分析" not in listing
    assert "優先顯示 · AI 模型判斷 · Vision 模型分析" in detail
    assert detail.index("模型短句保留完整內容") < detail.index("本機特徵尚未模型分析")


def test_ai_trace_page_explains_that_only_real_provider_calls_are_listed(client, app):
    create_admin(app)
    login(client)

    body = client.get("/ai/traces").get_data(as_text=True)

    assert "這裡不是照片庫" in body
    assert "哪些照片會出現在這裡" in body
    assert "真的開始呼叫外部或測試 Provider" in body
    assert "在呼叫 Provider 之前就被預算或設定阻擋" in body
    assert "不同照片" in body
    assert "10 萬筆粗估" in body
    assert "AI Trace 紀錄預設永久保存" in body
    assert 'href="/retention"' in body


def test_photo_cards_never_present_excluded_screenshot_or_severe_blur_as_high_score(client, app):
    create_admin(app)
    login(client)
    screenshot_id, blurry_id = add_photos(app, 2)
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            """
            UPDATE photos SET relative_path='截圖 2026-06-28.png',width=1034,height=802,format='PNG',
                camera_make=NULL,camera_model=NULL,screenshot_likelihood=1.0,blur_score=1638.33,
                contrast=27.51,e6_score=98.6,local_features_status='complete',
                local_candidate_score=100,eligible=1,exclusion_status='eligible'
            WHERE id=?
            """,
            (screenshot_id,),
        )
        connection.execute(
            """
            UPDATE photos SET relative_path='_DSC0007.jpg',width=6000,height=4000,format='JPEG',
                camera_make='SONY',screenshot_likelihood=0,blur_score=44.54,contrast=11.80,
                e6_score=100,local_features_status='complete',local_candidate_score=42.8,
                eligible=1,exclusion_status='eligible'
            WHERE id=?
            """,
            (blurry_id,),
        )

    listing = client.get("/photos").get_data(as_text=True)
    assert "本機候選品質 0.0" in listing
    assert "本機候選品質分開顯示" in listing
    assert "E6 顯示適合度僅供參考，不加入 AI 選片分" in listing

    detail = client.get(f"/photos/{blurry_id}").get_data(as_text=True)
    assert "本機品質分" in detail
    assert "模糊 44.54／對比 11.80" in detail
    assert "模糊 &lt; 60 且對比 &lt; 15" in detail
    assert "截圖可送模型分析，會同時參考本機與模型結果決定是否顯示" in detail
    assert "疑似缺陷保留供參考，不降低 AI 選片分" in detail


@pytest.mark.parametrize("status,badge,source", [
    ("eligible", "已排除", "已排除："),
    ("auto_excluded", "已排除", "已排除："),
    ("pending_review", "待確認", "待人工確認："),
])
def test_photo_cards_force_ineligible_selection_score_to_zero_but_keep_diagnostics(client, app, status, badge, source):
    create_admin(app)
    login(client)
    photo_id = add_photos(app, 1)[0]
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            "UPDATE photos SET eligible=0,e6_score=99,exclusion_status='eligible' WHERE id=?",
            (photo_id,),
        )
    app.extensions["inktime_photo_repository"].save_analysis(
        photo_id,
        None,
        "stage_one",
        "測試 Provider",
        "vision-model",
        valid_result(),
        "{}",
        ranking_score=98,
    )
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            "UPDATE photos SET eligible=0,exclusion_status=?,reject_reason='sexualized_content' WHERE id=?",
            (status, photo_id),
        )
        raw_score = float(
            connection.execute(
                "SELECT final_ranking_score FROM photo_analysis WHERE photo_id=?",
                (photo_id,),
            ).fetchone()[0]
        )

    body = client.get("/photos").get_data(as_text=True)

    assert f'AI 選片分 0.0（{source}' in body
    assert f'class="score-badge">{badge} 0.0</span>' in body
    if status == "pending_review":
        assert "判斷尚未確定" in body
        assert 'AI 選片分 0.0（已排除：' not in body
    assert f"模型原評分 {round(raw_score, 1)}" in body
    assert "E6 顯示適合度 99.0" in body


def test_photo_library_loads_200_per_page_and_keeps_filters(client, app):
    create_admin(app)
    login(client)
    photo_ids = add_photos(app, 201)
    with app.extensions["inktime_database"].session() as connection:
        connection.executemany(
            "UPDATE photos SET status='analyzed' WHERE id=?",
            [(photo_id,) for photo_id in photo_ids],
        )

    first = client.get("/photos?status=analyzed")
    first_body = first.get_data(as_text=True)
    assert first.status_code == 200
    assert first_body.count('class="photo-card"') == 200
    assert "目前顯示第 1–200 張" in first_body
    assert "第 1 / 2 頁" in first_body
    assert "status=analyzed&amp;page=2" in first_body
    assert '<option value="analyzed" selected>' in first_body

    second = client.get("/photos?status=analyzed&page=2")
    second_body = second.get_data(as_text=True)
    assert second.status_code == 200
    assert second_body.count('class="photo-card"') == 1
    assert "目前顯示第 201–201 張" in second_body
    assert "第 2 / 2 頁" in second_body

    clamped = client.get("/photos?status=analyzed&page=999")
    clamped_body = clamped.get_data(as_text=True)
    assert clamped.status_code == 200
    assert clamped_body.count('class="photo-card"') == 1
    assert "第 2 / 2 頁" in clamped_body


def test_review_thumbnail_accepts_string_root_and_rejects_invalid_sources(
    client, app, tmp_path, monkeypatch
):
    create_admin(app)
    login(client)
    photo_id = add_photos(app, 1)[0]
    root = tmp_path / "review-source"
    root.mkdir()
    Image.new("RGB", (80, 60), "#527f99").save(root / "photo.jpg")
    source_sha256 = sha256((root / "photo.jpg").read_bytes()).hexdigest()
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            "UPDATE libraries SET root_path=? WHERE id=(SELECT library_id FROM photos WHERE id=?)",
            (str(root), photo_id),
        )
        connection.execute(
            "UPDATE photos SET relative_path='photo.jpg',sha256=? WHERE id=?",
            (source_sha256, photo_id),
        )

    valid = client.get(f"/api/v1/review/photos/{photo_id}/thumbnail")
    assert valid.status_code == 200
    assert valid.mimetype == "image/jpeg"

    (root / "photo.jpg").unlink()
    retained = client.get(f"/api/v1/review/photos/{photo_id}/thumbnail")
    assert retained.status_code == 200
    assert retained.mimetype == "image/jpeg"
    assert retained.headers["X-InkTime-Photo-Source"] == "retained-preview"

    with app.extensions["inktime_database"].session() as connection:
        connection.execute("UPDATE photos SET relative_path='../outside.jpg' WHERE id=?", (photo_id,))
    assert client.get(f"/api/v1/review/photos/{photo_id}/thumbnail").status_code == 400

    with app.extensions["inktime_database"].session() as connection:
        connection.execute("UPDATE photos SET relative_path='photo.jpg' WHERE id=?", (photo_id,))
    Image.new("RGB", (80, 60), "#527f99").save(root / "photo.jpg")
    monkeypatch.setattr(
        app.extensions["inktime_thumbnail_cache"],
        "_get_or_create_locked",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("thumbnail failed")),
    )
    unavailable = client.get(f"/api/v1/review/photos/{photo_id}/thumbnail")
    assert unavailable.status_code == 503
    assert unavailable.json["error_code"] == "THUMB-001"


def test_rendering_console_exposes_layout_e6_and_manual_crop_controls(client, app, tmp_path):
    app.extensions["inktime_settings_repository"].update(
        "analysis.execution_mode", "automatic_ai", changed_by="test", source_ip="127.0.0.1"
    )
    create_admin(app)
    login(client)
    photo_id = add_photos(app, 1)[0]
    photo_root = tmp_path / "rendering-preview"
    photo_root.mkdir()
    Image.new("RGB", (900, 600), "#527f99").save(photo_root / "0.jpg")
    result = valid_result()
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            "UPDATE libraries SET root_path=? WHERE id=(SELECT library_id FROM photos WHERE id=?)",
            (str(photo_root), photo_id),
        )
        connection.execute(
            """
            UPDATE photos SET status='analyzed',captured_at='2020-07-20T10:00:00',
                e6_score=82,e6_contrast_score=84,e6_subject_score=80,e6_skin_score=78,
                e6_text_score=86,crop_focus_x=.72,crop_focus_y=.38,crop_method='saliency'
            WHERE id=?
            """,
            (photo_id,),
        )
    app.extensions["inktime_photo_repository"].save_analysis(
        photo_id,
        None,
        "stage_one",
        "測試 Provider",
        "vision-model",
        result,
        "{}",
        ranking_score=88,
    )
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            "UPDATE photos SET local_features_status='complete' WHERE id=?",
            (photo_id,),
        )

    page = client.get("/rendering")
    body = page.get_data(as_text=True)
    assert page.status_code == 200
    assert "智慧裁切與版型預覽" in body
    assert "相框方向與空間利用" in body
    assert "完整顯示" in body
    assert "完整顯示（建議）" not in body
    assert "背景工作未提供 Preview 結果" in body
    assert "URL.revokeObjectURL" in body
    assert "new AbortController" in body
    assert "compositionPreviewController?.abort()" in body
    assert "effectiveFit=adaptive?'contain':automatic&&frameFitMode.value==='stretch_fill'?'cover':frameFitMode.value" in body
    assert "fit_mode:adaptive?'contain':automatic&&frameFitMode.value==='stretch_fill'?'cover':frameFitMode.value" in body
    assert "雙照片拼版" in body
    assert "月曆相框" in body
    assert "天氣＋室內溫溼度" in body
    assert "E6 總分" in body
    assert "歷年今日優先" in body

    landscape = client.get(
        f"/api/v1/rendering/preview/{photo_id}?layout=photo_info&orientation=landscape&fit_mode=contain"
    )
    assert landscape.status_code == 202
    created = landscape.get_json()
    WorkerRunner(app).run_once()
    status = client.get(created["status_url"])
    assert status.status_code == 200
    completed = client.get(status.get_json()["result"]["preview_url"])
    assert completed.status_code == 200
    assert Image.open(BytesIO(completed.data)).size == (800, 480)

    invalid_orientation = client.get(f"/api/v1/rendering/preview/{photo_id}?orientation=diagonal")
    assert invalid_orientation.status_code == 400

    response = client.patch(
        f"/api/v1/photos/{photo_id}/crop",
        json={"mode": "manual", "x": 0.2, "y": 0.8},
        headers={"X-CSRF-Token": csrf(client)},
    )
    assert response.status_code == 200
    with app.extensions["inktime_database"].session() as connection:
        row = connection.execute(
            "SELECT crop_manual_x,crop_manual_y FROM photos WHERE id=?", (photo_id,)
        ).fetchone()
    assert tuple(row) == (0.2, 0.8)


def test_photo_detail_backfills_local_e6_and_crop_without_model(client, app, tmp_path):
    create_admin(app)
    login(client)
    root = tmp_path / "legacy-photo"
    root.mkdir()
    Image.new("RGB", (900, 600), "#587d98").save(root / "memory.jpg")
    repository = app.extensions["inktime_photo_repository"]
    library_id = repository.ensure_library("舊照片", Path(root))
    now = "2026-07-20T00:00:00+00:00"
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            """
            INSERT INTO photos(id,library_id,relative_path,status,created_at,updated_at)
            VALUES ('legacy-photo',?,?,'analyzed',?,?)
            """,
            (library_id, "memory.jpg", now, now),
        )
        connection.execute("UPDATE photos SET sha256=? WHERE id='legacy-photo'",
                           (sha256((root / "memory.jpg").read_bytes()).hexdigest(),))
    repository.save_analysis("legacy-photo", None, "stage_one", "test", "vision", valid_result(), "{}")

    page = client.get("/photos/legacy-photo")

    assert page.status_code == 200
    body = page.get_data(as_text=True)
    assert "E6 適合度" in body
    assert "原始照片目前無法讀取" not in body
    with app.extensions["inktime_database"].session() as connection:
        photo = connection.execute(
            "SELECT e6_score,crop_focus_x,crop_method FROM photos WHERE id='legacy-photo'"
        ).fetchone()
        usage_count = connection.execute("SELECT COUNT(*) FROM api_usage").fetchone()[0]
    assert photo["e6_score"] is not None
    assert photo["crop_focus_x"] is not None
    assert photo["crop_method"] in {"faces", "saliency"}
    assert usage_count == 0


@pytest.mark.parametrize("field", ["schema", "system_prompt", "memory_weight", "favorite_bonus"])
def test_scoring_rejects_locked_contract_changes(client, app, field):
    create_admin(app)
    login(client)
    repo = app.extensions["inktime_scoring_repository"]
    before = repo.current()
    for path in ("/api/v1/scoring/profiles", "/api/v1/scoring/prompt/preview"):
        payload = {"rules": "互動清楚約 70 分。", field: 99}
        if path.endswith("profiles"):
            payload["name"] = "不合法的契約變更"
        response = client.post(path, json=payload, headers={"X-CSRF-Token": csrf(client)})
        assert response.status_code == 400
    assert repo.current() == before


def test_prompt_preview_has_no_side_effects_and_uses_live_settings(client, app, monkeypatch):
    actor = create_admin(app)
    login(client)
    repo = app.extensions["inktime_scoring_repository"]
    settings = app.extensions["inktime_settings_repository"]
    before = repo.current()
    # Settings can be changed independently of a scoring-profile history row.
    settings.update("analysis.scoring_rules", "目前設定的短版規則", changed_by=actor, source_ip="test")
    providers = app.extensions["inktime_provider_repository"]
    providers.save({"name": "Preview fixture", "kind": "openai_compatible",
                    "base_url": "https://provider.invalid/v1", "enabled": True,
                    "api_key": "secret-preview-fixture", "model": "fixture-vision"}, user_id=actor)

    def forbid_transport(*_args, **_kwargs):
        pytest.fail("A prompt preview must not construct or call a provider")

    monkeypatch.setattr(app.extensions["inktime_provider_service"], "build_router", forbid_transport)
    saved = client.get("/api/v1/scoring/prompt")
    assert saved.status_code == 200
    assert saved.json["rules"] == "目前設定的短版規則"
    assert saved.json["profile_matches_settings"] is False
    assert saved.json["providers"][0]["model"] == "fixture-vision"
    assert "secret-preview-fixture" not in saved.get_data(as_text=True)
    assert "provider.invalid" not in saved.get_data(as_text=True)
    draft_rules = "memory_score：互動清楚約 70 分。"
    response = client.post("/api/v1/scoring/prompt/preview", json={"rules": draft_rules},
                           headers={"X-CSRF-Token": csrf(client)})
    assert response.status_code == 200
    assert response.json["is_draft"] is True
    assert response.json["system_prompt"].count(draft_rules) == 1
    assert response.json["schema"] == saved.json["schema"]
    assert response.json["char_delta"] == len(draft_rules) - len(saved.json["rules"])
    assert repo.current() == before
    assert settings.get("analysis.scoring_rules") == "目前設定的短版規則"
    lab = client.get("/api/v1/scoring/prompt?scope=scoring_test").json
    assert lab["system_prompt"] == saved.json["system_prompt"]
    assert {field["name"] for field in saved.json["fields"]} == {
        "schema_version", "types", "memory_score", "visual_score", "special_level",
        "side_caption", "visible_detail", "landmark", "content_filter", "display_exclusion", "visual_orientation",
    }
    assert "repair_prompt" not in saved.json
    assert saved.json["prompt_chars"] == len(saved.json["system_prompt"])
    assert client.get("/api/v1/scoring/prompt?scope=unknown").status_code == 400


@pytest.mark.parametrize("rules", [None, {}, 12, "", "   ", "字" * 12001])
def test_prompt_editor_rejects_invalid_rules(client, app, rules):
    create_admin(app)
    login(client)
    for path in ("/api/v1/scoring/profiles", "/api/v1/scoring/prompt/preview"):
        payload = {"rules": rules}
        if path.endswith("profiles"):
            payload["name"] = "無效參考"
        response = client.post(path, json=payload, headers={"X-CSRF-Token": csrf(client)})
        assert response.status_code == 400


def test_prompt_short_rules_save_restore_and_escape_html(client, app):
    create_admin(app)
    login(client)
    repo = app.extensions["inktime_scoring_repository"]
    before = repo.current()
    rules = "memory_score：互動 70 分。<script>alert(1)</script>"
    response = client.post("/api/v1/scoring/profiles", json={"name": "短版", "rules": rules},
                           headers={"X-CSRF-Token": csrf(client)})
    assert response.status_code == 201
    saved = client.get("/api/v1/scoring/prompt").json
    assert saved["rules"] == rules
    assert saved["profile_matches_settings"] is True
    page = client.get("/scoring").get_data(as_text=True)
    assert '<script>alert(1)</script>' not in page
    assert '&lt;script&gt;alert(1)&lt;/script&gt;' in page
    assert 'type="range"' not in page
    for section in ("prompt-contract", "prompt-editor", "prompt-preview", "ranking-formula"):
        assert f'id="{section}"' in page
    restored = client.post(f"/api/v1/scoring/profiles/{before['id']}/restore",
                           headers={"X-CSRF-Token": csrf(client)})
    assert restored.status_code == 201
    assert restored.json["id"] != before["id"]
    assert client.get("/api/v1/scoring/prompt").json["rules"] == before["rules"]


def test_prompt_permissions_and_csrf(client, app):
    create_admin(app)
    assert client.get("/api/v1/scoring/prompt").status_code == 401
    login(client)
    payload = {"rules": "互動清楚約 70 分。"}
    assert client.post("/api/v1/scoring/prompt/preview", json=payload).status_code == 403
    app.extensions["inktime_auth_repository"].create_user("prompt-viewer", "safe-viewer-password", "viewer")
    login(client, "prompt-viewer", "safe-viewer-password")
    assert client.get("/api/v1/scoring/prompt").status_code == 200
    assert 'id="scoring-profile-form"' not in client.get("/scoring").get_data(as_text=True)
    assert client.post("/api/v1/scoring/prompt/preview", json=payload,
                       headers={"X-CSRF-Token": csrf(client)}).status_code == 403
    assert client.post("/api/v1/scoring/profiles", json={"name": "拒絕", **payload},
                       headers={"X-CSRF-Token": csrf(client)}).status_code == 403


def test_manual_caption_without_analysis_is_rejected_atomically(client, app):
    create_admin(app)
    login(client)
    photo_id = add_photos(app, 1)[0]
    response = client.patch(f"/api/v1/photos/{photo_id}",
        json={"favorite": True, "captured_at": "2026-07-17T10:00:00", "types": ["家庭"],
              "side_caption": "值得收藏的一天"},
        headers={"X-CSRF-Token": csrf(client)})
    assert response.status_code == 400
    with app.extensions["inktime_database"].session() as connection:
        assert connection.execute("SELECT favorite FROM photos WHERE id=?", (photo_id,)).fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM photo_manual_dates WHERE photo_id=?", (photo_id,)).fetchone()[0] == 0


def test_unanalyzed_photo_accepts_favorite_and_date_independently(client, app):
    create_admin(app)
    login(client)
    photo_id = add_photos(app, 1)[0]
    url = f"/api/v1/photos/{photo_id}"
    headers = {"X-CSRF-Token": csrf(client)}
    assert client.patch(url, json={"captured_at": "2026-07-17T10:00:00"}, headers=headers).status_code == 200
    assert client.patch(url, json={"favorite": True}, headers=headers).status_code == 200
    with app.extensions["inktime_database"].session() as connection:
        row = connection.execute("SELECT favorite,captured_at FROM photos WHERE id=?", (photo_id,)).fetchone()
        assert tuple(row) == (1, "2026-07-17T10:00:00")
        assert connection.execute("SELECT COUNT(*) FROM photo_analysis WHERE photo_id=?", (photo_id,)).fetchone()[0] == 0
