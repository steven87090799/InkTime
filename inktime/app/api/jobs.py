from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import Blueprint, Response, abort, current_app, g, render_template, request, stream_with_context

from inktime.app.core.json_values import (
    JsonScalarError,
    json_bool,
    json_int,
    json_object_payload,
    nullable_json_float,
    optional_json_int,
)
from inktime.app.core.idempotency import request_fingerprint, scoped_idempotency_key
from inktime.app.domain.analysis.plan import stored_analysis_fingerprint, canonical_json, fingerprint, normalize_analysis_strategy, analysis_output_token_cap
from inktime.app.domain.analysis.execution_mode import execution_mode, permits_automatic_ai
from inktime.app.domain.jobs.settings import validate_worker_settings
from inktime.app.web.ai_readiness import ai_readiness_snapshot
from inktime.app.services.jobs import InvalidJobTransition, JobService
from inktime.app.repositories.analysis_reservations import AnalysisReservationConflict
from inktime.app.web.access import administrator_required, login_required
from inktime.app.web.error_messages import explain_error


bp = Blueprint("jobs", __name__)
JOB_ITEM_PAGE_SIZE = 100


def _seasonal():
    return current_app.extensions["inktime_seasonal_analysis_service"]


def _seasonal_status():
    page = request.args.get("page", 1, type=int)
    if page is None or not 1 <= page <= 100000:
        abort(400, description="分頁不合法")
    service = _seasonal()
    target = service.today() + timedelta(days=int(service.settings.get("analysis.prepare_ahead_days", 1)))
    state = service.repository.status(target, service.window(), offset=(page - 1) * 100)
    now = datetime.now(timezone.utc)
    state["require_ack"] = service.settings.get("analysis.require_delivery_ack", True)
    state["waiting_reason"] = service.waiting_reason(now) if service.preparation_target(now) is None else None
    state["waiting_for_display_ack"] = state["waiting_reason"] == "waiting_for_morning_delivery_ack"
    return state


@bp.get("/analysis/seasonal")
@administrator_required
def seasonal_page():
    return render_template("seasonal_analysis.html", state=_seasonal_status(), enabled=_seasonal().enabled())


@bp.get("/api/v1/analysis/seasonal")
@administrator_required
def seasonal_status():
    return _seasonal_status()


@bp.post("/api/v1/analysis/seasonal/run")
@administrator_required
def seasonal_run():
    service = _seasonal()
    if not service.enabled():
        return {"message": "請先在設定啟用「歷年同期按需 AI 分析」"}, 409
    try:
        result = service.ensure()
    except ValueError as exc:
        return {"message": str(exc)}, 409
    return result


@bp.post("/api/v1/analysis/seasonal/tasks/<int:task_id>/retry")
@administrator_required
def seasonal_retry(task_id: int):
    payload = _payload()
    try:
        job_id = _seasonal().retry(task_id, str(g.user["id"]), accept_possible_charge=payload.get("accept_possible_charge") is True)
    except ValueError as exc:
        return {"message": str(exc)}, 409
    return {"id": job_id, "detail_url": f"/jobs/{job_id}"}, 201


@bp.post("/api/v1/analysis/seasonal/rerun/<stage>")
@administrator_required
def seasonal_rerun(stage: str):
    payload = _payload()
    service, actor = _seasonal(), str(g.user["id"])
    try:
        if stage == "preview":
            return service.rerun_preview(actor)
        if stage == "acknowledge":
            if payload.get("accept_additional_cost") is not True:
                raise ValueError("必須確認全部重跑將再次計費")
            service.rerun_acknowledge(str(payload.get("token", "")), actor)
            return {"stage": 2}
        if stage == "execute":
            job_id = service.rerun(str(payload.get("token", "")), actor,
                str(payload.get("confirmation_phrase", "")), payload.get("accept_additional_cost") is True)
            return {"id": job_id, "detail_url": f"/jobs/{job_id}"}, 201
        abort(404)
    except ValueError as exc:
        return {"message": str(exc)}, 409


JOB_STATUS_LABELS = {
    "pending": "等待啟動",
    "preparing": "準備中",
    "running": "執行中",
    "pausing": "正在暫停",
    "paused": "已暫停",
    "retrying": "正在重試",
    "completed": "已完成",
    "completed_with_errors": "已完成，但有失敗項目",
    "failed": "執行失敗",
    "cancelled": "已取消",
    "budget_exceeded": "因成本安全規則暫停",
}


def _job_item_view(item, kind="analysis") -> dict:
    status = str(item["status"])
    stage = str(item["stage"])
    attempts = int(item["attempts"] or 0)
    code = str(item["error_code"] or "")
    if stage == "virtual_no_content":
        result = json.loads(str(item["result_json"] or "{}"))
        return {
            "explanation_title": "掃描完成，但這次沒有產生虛擬畫面",
            "explanation_detail": str(result.get("message") or "正式版本沒有變更。"),
            "explanation_tone": "neutral",
        }
    if stage == "no_content":
        return {
            "explanation_title": "目前沒有可顯示照片",
            "explanation_detail": "加入照片後，下次排程會再檢查。",
            "explanation_tone": "neutral",
        }
    if status == "completed" and stage == "local_fallback":
        return {
            "explanation_title": "本機備援完成（未呼叫模型）",
            "explanation_detail": (
                "這張照片沒有進入 Vision 呼叫；當時的 AI 選片模式或每日／每月上限只允許部分照片，"
                "所以工作改存本機品質結果。這不等於模型分析成功。"
            ),
            "explanation_tone": "warning",
        }
    if status == "completed" and stage == "prefilter":
        return {
            "explanation_title": "本機預篩選完成（未呼叫模型）",
            "explanation_detail": "照片在送出前已被本機規則排除，因此沒有傳給 Vision 模型。",
            "explanation_tone": "neutral",
        }
    if status == "completed" and stage == "local":
        return {
            "explanation_title": "本機分析完成（未呼叫模型）",
            "explanation_detail": "這是一筆只使用本機影像特徵的結果，沒有 Provider Token 或模型文案。",
            "explanation_tone": "neutral",
        }
    if status == "completed" and stage == "cache":
        return {
            "explanation_title": "已沿用模型快取",
            "explanation_detail": "相同照片與分析設定已有模型結果；本次未重複呼叫 Provider。",
            "explanation_tone": "success",
        }
    if status == "completed" and stage == "inherited":
        return {
            "explanation_title": "已沿用相同照片的模型結果",
            "explanation_detail": "系統找到相同影像與分析設定的既有結果；本次未重複呼叫 Provider。",
            "explanation_tone": "success",
        }
    if status == "completed":
        return {
            "explanation_title": "已成功",
            "explanation_detail": (
                f"過程中曾重試 {attempts - 1} 次；最後一次已成功，舊錯誤不影響結果。"
                if attempts > 1
                else "模型結果已成功儲存。" if kind == "analysis" and stage == "single" else "工作項目已成功完成。"
            ),
            "explanation_tone": "success",
        }
    if status == "running":
        return {
            "explanation_title": "正在處理",
            "explanation_detail": "Worker 已領取此項目，正在執行目前階段。",
            "explanation_tone": "active",
        }
    if status == "pending" and code in {"VLM-001", "VLM-002", "VLM-005", "AI-PROVIDER-TIMEOUT", "AI-PROVIDER-UNAVAILABLE"}:
        return {
            "explanation_title": "等待 Provider／額度恢復",
            "explanation_detail": "照片尚未送出，保留排隊且不消耗分析重試次數；到期後自動再檢查。",
            "explanation_tone": "neutral",
        }
    if status == "pending" and not code:
        return {
            "explanation_title": "等待 Worker",
            "explanation_detail": "此照片仍在 Queue，尚未送進模型。",
            "explanation_tone": "neutral",
        }
    if status == "cancelled":
        return {
            "explanation_title": "已取消",
            "explanation_detail": "此照片不會再送進模型。",
            "explanation_tone": "neutral",
        }

    provider_message = ""
    provider_response_text = str(item["latest_provider_response"] or "")
    try:
        provider_payload = json.loads(provider_response_text)
        provider_error = provider_payload.get("error") if isinstance(provider_payload, dict) else None
        if isinstance(provider_error, dict):
            provider_message = str(provider_error.get("message") or "").strip()
    except (json.JSONDecodeError, TypeError, ValueError):
        provider_message = ""
    explanation = explain_error(
        code,
        "；".join(value for value in (str(item["error_message"] or ""), provider_message) if value),
        item["latest_http_status"],
    )
    return {
        "explanation_title": explanation["title"],
        "explanation_detail": explanation["detail"],
        "explanation_action": explanation["action"],
        "user_error": explanation,
        "explanation_tone": "error",
    }


def _job_performance_view(job) -> dict:
    settings_repository = current_app.extensions["inktime_settings_repository"]
    runtime_config = current_app.extensions["inktime_runtime_config"]
    try:
        job_settings = validate_worker_settings(json.loads(str(job["settings_json"] or "{}")))
    except (json.JSONDecodeError, TypeError, ValueError):
        job_settings = {}
    configured_concurrency = max(
        1,
        int(job_settings.get("concurrency", settings_repository.get("analysis.concurrency"))),
    )
    worker_cap = max(1, int(runtime_config.worker_concurrency))
    effective_concurrency = min(configured_concurrency, worker_cap)
    with current_app.extensions["inktime_database"].session() as connection:
        timing = connection.execute(
            """
            SELECT COUNT(*) samples,
                   AVG((julianday(completed_at)-julianday(started_at))*86400.0) average_seconds
            FROM job_items
            WHERE job_id=? AND status='completed'
              AND stage IN ('single','stage_one','stage_two')
              AND started_at IS NOT NULL AND completed_at IS NOT NULL
            """,
            (str(job["id"]),),
        ).fetchone()
    average_seconds = float(timing["average_seconds"] or 0)
    estimated_days = (
        average_seconds * 100_000 / effective_concurrency / 86_400 if average_seconds > 0 else None
    )
    return {
        "measured_at": datetime.now(timezone.utc).isoformat(),
        "configured_concurrency": configured_concurrency,
        "worker_cap": worker_cap,
        "effective_concurrency": effective_concurrency,
        "samples": int(timing["samples"] or 0),
        "average_seconds": round(average_seconds, 1) if average_seconds > 0 else None,
        "estimated_100k_days": round(estimated_days, 1) if estimated_days is not None else None,
    }


def _job_status_view(job) -> dict:
    job_id = str(job["id"])
    status = str(job["status"])
    with current_app.extensions["inktime_database"].session() as connection:
        rows = connection.execute(
            "SELECT status,stage,COUNT(*) count FROM job_items WHERE job_id=? GROUP BY status,stage",
            (job_id,),
        ).fetchall()
        provider_wait = connection.execute(
            "SELECT COUNT(*) count,MIN(available_at) retry_at FROM job_items "
            "WHERE job_id=? AND status='pending' AND available_at>? "
            "AND error_code IN ('VLM-001','VLM-002','VLM-005','AI-PROVIDER-TIMEOUT','AI-PROVIDER-UNAVAILABLE')",
            (job_id, datetime.now(timezone.utc).isoformat()),
        ).fetchone()
        budget_candidate = connection.execute(
            """
            SELECT photo_id FROM job_items
            WHERE job_id=? AND status='pending' AND started_at IS NOT NULL
            ORDER BY started_at DESC,id DESC LIMIT 1
            """,
            (job_id,),
        ).fetchone()
        budget_unknown = (
            connection.execute(
                """
                SELECT provider_id,provider,model FROM api_usage
                WHERE photo_id=? AND cost_source='unknown'
                ORDER BY id DESC LIMIT 1
                """,
                (budget_candidate["photo_id"],),
            ).fetchone()
            if budget_candidate and budget_candidate["photo_id"]
            else None
        )
    counts: dict[str, int] = {}
    stage_counts: dict[tuple[str, str], int] = {}
    for row in rows:
        status_key = str(row["status"])
        count = int(row["count"])
        counts[status_key] = counts.get(status_key, 0) + count
        stage_counts[(status_key, str(row["stage"]))] = count
    model_completed = sum(
        count
        for (item_status, item_stage), count in stage_counts.items()
        if item_status == "completed" and item_stage in {"single", "stage_one", "stage_two"}
    )
    local_completed = sum(
        count
        for (item_status, item_stage), count in stage_counts.items()
        if item_status == "completed" and item_stage in {"local", "local_fallback", "prefilter"}
    )
    reused_completed = sum(
        count
        for (item_status, item_stage), count in stage_counts.items()
        if item_status == "completed" and item_stage in {"cache", "inherited"}
    )
    completed = int(job["completed_items"] or 0)
    failed = int(job["failed_items"] or 0)
    total = int(job["total_items"] or 0)
    processed = completed + failed
    summary = {
        "pending": "工作已建立，正在等待啟動。",
        "preparing": "正在準備分析計畫與照片清單。",
        "running": "Worker 正在處理照片；此頁每 3 秒自動更新。",
        "pausing": "正在等目前的照片處理完成後暫停。",
        "paused": "工作已暫停；請查看下方錯誤與工作事件，確認設定後按「繼續處理」可恢復。",
        "retrying": "正在重新處理先前暫時失敗的項目。",
        "completed": "所有工作項目都已處理完成。",
        "completed_with_errors": "工作已結束，但仍有失敗項目可重跑。",
        "failed": "工作無法繼續；請查看下方錯誤或 AI Trace。",
        "cancelled": "工作已取消；尚未處理的照片不會送出。",
        "budget_exceeded": "工作已由成本安全規則暫停，尚未完成的照片仍保留在 Queue。",
    }.get(status, "工作狀態已更新。")
    if job["kind"] == "scan":
        summary = {
            "running": "Worker 正在掃描照片。掃描結束後會顯示檔案統計。",
            "completed": "掃描已結束。請查看下方成功、略過與失敗的檔案統計。",
            "failed": "掃描工作無法完成。請查看此工作的事件紀錄。",
            "cancelled": "掃描工作已取消。",
        }.get(status, summary)
    action_url = None
    action_label = None
    blocker_code = None
    if status in {"running", "retrying"} and provider_wait["count"] and not counts.get("running", 0):
        zone = str(current_app.extensions["inktime_settings_repository"].get("general.timezone", "Asia/Taipei"))
        retry_at = datetime.fromisoformat(provider_wait["retry_at"]).astimezone(ZoneInfo(zone))
        summary = (
            f"Provider 冷卻、限流或每日免費額度等待中；{provider_wait['count']} 張照片保留排隊，"
            f"未送出且未消耗分析重試次數。預計 {retry_at:%Y-%m-%d %H:%M:%S}（{zone}）再檢查；"
            "暫時錯誤不會提前切換到受每日免費額度優先保護的付費模型。"
        )
        blocker_code = "PROVIDER-WAIT"
        action_url, action_label = "/providers", "查看模型與免費額度設定"
    if status == "budget_exceeded":
        from inktime.app.services.budgets import BudgetExceeded

        budgets = current_app.extensions["inktime_budget_service"]
        snapshot = budgets.snapshot(
            job_id,
            (
                str(budget_candidate["photo_id"])
                if budget_candidate and budget_candidate["photo_id"]
                else None
            ),
        )
        if snapshot.get("job_limit") is not None and float(
            snapshot.get("job_effective", 0)
        ) >= float(snapshot["job_limit"]):
            blocker_code = "BUDGET-001"
            summary = "這個工作的預算上限已用完；提高預算或建立新工作後才能繼續。"
        else:
            try:
                budgets.assert_snapshot_allowed(job_id, snapshot)
            except BudgetExceeded as exc:
                blocker_code = "BUDGET-002"
                summary = f"{exc}，工作已暫停。"
                action_url = "/settings?search=budget"
                action_label = "查看預算設定"
            else:
                summary = "工作仍暫停，目前已確認的支出未達停止上限。繼續時會重新檢查預算。"
        if snapshot.get("photo_unknown_count") or snapshot.get("job_unknown_count"):
            provider_label = str(budget_unknown["provider"]) if budget_unknown else "先前請求"
            summary += f" 另有 {provider_label} 歷史費用尚待核對，請先查閱付費操作。"
    tone = (
        "success"
        if status == "completed"
        else "error"
        if status in {"failed", "completed_with_errors"}
        else "warning"
        if status in {"paused", "pausing", "budget_exceeded", "cancelled"}
        else "active"
        if status in {"running", "retrying", "preparing"}
        else "neutral"
    )
    return {
        "status": status,
        "status_label": "等待 Provider／額度恢復" if blocker_code == "PROVIDER-WAIT" else JOB_STATUS_LABELS.get(status, status),
        "status_summary": summary,
        "status_tone": tone,
        "blocker_code": blocker_code,
        "action_url": action_url,
        "action_label": action_label,
        "processed_items": processed,
        "pending_items": counts.get("pending", 0),
        "running_items": counts.get("running", 0),
        "model_completed_items": model_completed,
        "local_completed_items": local_completed,
        "reused_items": reused_completed,
        "progress_percent": round(processed * 100 / total) if total else 0,
        "last_activity_at": job["heartbeat_at"] or job["created_at"],
        "provider_waiting_items": int(provider_wait["count"]),
        "provider_retry_at": provider_wait["retry_at"],
    }


def _service() -> JobService:
    return current_app.extensions["inktime_job_service"]


def _repository():
    return current_app.extensions["inktime_job_repository"]


def _payload() -> dict:
    return json_object_payload(request, maximum_bytes=256 * 1024, error_prefix="JOB-001")


def _analysis_plan(strategy: str) -> tuple[dict, str]:
    analysis = current_app.extensions["inktime_analysis_service"]
    settings = current_app.extensions["inktime_settings_repository"]
    scoring = dict(current_app.extensions["inktime_scoring_repository"].current())
    mode = execution_mode(settings)
    provider_route = []
    if strategy != "local":
        if not permits_automatic_ai(mode):
            raise ValueError("目前分析模式不允許建立模型工作")
        provider_route = current_app.extensions["inktime_provider_service"].usable_route_snapshot()
        if not provider_route:
            raise ValueError("目前沒有已啟用且設定完整的 Vision Provider")
    plan = analysis.build_plan(
        strategy=strategy,
        provider_route=provider_route,
        scoring_profile_id=str(scoring["id"]),
    )
    return plan, canonical_json(plan)


def _estimate_plan(count: int, strategy: str, plan: dict) -> dict:
    route = plan.get("provider_route") or []
    model = str((route[0].get("model") if route else None) or plan.get("model") or "")
    pricing = (current_app.extensions["inktime_provider_repository"].pricing(str(route[0]["provider_id"])).get(model)
               if route else None)
    settings = current_app.extensions["inktime_settings_repository"]
    cap = analysis_output_token_cap(settings)
    estimate = _service().estimate(count, strategy, pricing=pricing, output_tokens=cap)
    alternatives = []
    for channel in route:
        routed_model = str(channel.get("model") or plan.get("model") or "")
        routed_price = current_app.extensions["inktime_provider_repository"].pricing(str(channel["provider_id"])).get(routed_model)
        alternative = _service().estimate(count, strategy, pricing=routed_price, output_tokens=cap)
        alternatives.append({"provider_id": channel["provider_id"], "model": routed_model,
                             "price_known": alternative["price_known"], "maximum_cost": alternative["maximum_cost"]})
    if alternatives:
        estimate["maximum_cost"] = max(item["maximum_cost"] for item in alternatives) if all(item["price_known"] for item in alternatives) else None
    return {**estimate, "route_estimates": alternatives,
            "model": model, "provider_id": route[0]["provider_id"] if route else None}


def _job_or_404(job_id: str):
    repository = _repository()
    job = repository.get(job_id)
    if job is None or not repository.can_access(
        job_id,
        str(g.user["id"]),
        administrator=str(g.user["role"]) == "administrator",
    ):
        abort(404)
    return job


def _available_job_actions(job) -> list[str]:
    status = str(job["status"])
    actions: list[str] = []
    if status == "pending":
        actions.append("start")
    if status in {"running", "retrying"}:
        actions.append("pause")
    if status in {"paused", "budget_exceeded"}:
        if json.loads(job["settings_json"] or "{}").get("complementary_lane") == "openai_backfill":
            actions.append("recheck-openai")
        else:
            actions.append("resume")
    if status not in {"completed", "completed_with_errors", "failed", "cancelled"}:
        actions.append("cancel")
    if job["kind"] != "analysis_batch" and status in {"failed", "completed_with_errors"} and int(job["failed_items"] or 0) > 0 and not json.loads(job["settings_json"]).get("seasonal_analysis"):
        actions.append("retry-failed")
        if str(job["kind"]) == "analysis" and normalize_analysis_strategy(job["strategy"]) != "local":
            actions.append("retry-failed-current")
    return actions


@bp.get("/jobs")
@login_required
def jobs_page():
    jobs = (
        _repository().list()
        if str(g.user["role"]) == "administrator"
        else _repository().list_for_user(str(g.user["id"]))
    )
    settings_repository = current_app.extensions["inktime_settings_repository"]
    provider_service = current_app.extensions["inktime_provider_service"]
    mode = execution_mode(settings_repository)
    usable_routes = provider_service.usable_route_snapshot()
    automatic_ai_enabled = permits_automatic_ai(mode)
    model_provider_available = bool(automatic_ai_enabled and usable_routes and mode != "seasonal_ai")
    if mode == "seasonal_ai":
        model_provider_message = "歷年同期模式請從「同期分析進度」補齊照片、手動重試或確認全部重跑。"
        model_provider_action = ("同期分析進度", "/analysis/seasonal")
    elif not automatic_ai_enabled:
        mode_label = {
            "disabled": "完全停用",
            "local_only": "僅使用本機選片",
            "local_with_manual_ai": "本機選片＋手動 AI",
        }.get(mode, mode)
        model_provider_message = (
            f"目前分析執行模式是「{mode_label}」，因此不允許建立自動 Vision 工作。"
        )
        model_provider_action = ("前往設定並搜尋「分析執行模式」", "/settings?search=分析執行模式")
    else:
        model_provider_message = (
            "分析模式已允許自動 AI，但目前沒有同時符合啟用、Vision 能力、Base URL，"
            "以及 API Key（本機 Ollama 除外）的 Provider。"
        )
        model_provider_action = ("前往模型與 API", "/providers")
    return render_template(
        "jobs.html",
        jobs=jobs,
        job_status_labels=JOB_STATUS_LABELS,
        model_provider_available=model_provider_available,
        model_provider_message=model_provider_message if not model_provider_available else "",
        model_provider_action=model_provider_action if not model_provider_available else None,
        usable_provider_count=len(usable_routes),
        ai_readiness=ai_readiness_snapshot(
            settings_repository,
            current_app.extensions["inktime_provider_repository"],
            provider_service,
        ),
    )


def _first_item_result(items):
    raw = items[0]["result_json"] if items else None
    if not raw:
        return None
    try:
        return json.loads(str(raw))
    except json.JSONDecodeError:
        return None


@bp.get("/jobs/<job_id>")
@login_required
def job_detail(job_id: str):
    job = _job_or_404(job_id)
    total_pages = max(1, math.ceil(int(job["total_items"] or 0) / JOB_ITEM_PAGE_SIZE))
    page = min(max(1, request.args.get("page", 1, type=int)), total_pages)
    items = [
        {**dict(item), **_job_item_view(item, job["kind"])}
        for item in _repository().list_items(
            job_id,
            limit=JOB_ITEM_PAGE_SIZE,
            offset=(page - 1) * JOB_ITEM_PAGE_SIZE,
        )
    ]
    return render_template(
        "job_detail.html",
        job=job,
        items=items,
        scan_result=_first_item_result(items) if job["kind"] == "scan" else None,
        job_view=_job_status_view(job),
        job_status_labels=JOB_STATUS_LABELS,
        available_actions=_available_job_actions(job),
        performance=_job_performance_view(job) if job["kind"] == "analysis" else None,
        page=page,
        total_pages=total_pages,
        range_start=(page - 1) * JOB_ITEM_PAGE_SIZE + 1 if items else 0,
        range_end=(page - 1) * JOB_ITEM_PAGE_SIZE + len(items),
    )


@bp.post("/api/v1/jobs")
@administrator_required
def create_job():
    payload = _payload()
    if "photo_ids" in payload:
        ids = payload["photo_ids"]
        if not isinstance(ids, list) or not 1 <= len(ids) <= 100_000 or any(not isinstance(v, str) or not v.strip() for v in ids):
            return {"message": "photo_ids 必須是非空文字清單"}, 400
    if payload.get("photo_ids") is not None and payload.get("limit") is not None:
        return {"message": "指定照片清單與張數上限請擇一使用"}, 400
    try:
        settings = validate_worker_settings(payload.get("settings", {}))
    except ValueError as exc:
        return {"message": str(exc)}, 400
    try:
        budget = nullable_json_float(
            payload,
            "budget_limit",
            minimum=0,
            maximum=1_000_000,
            error_prefix="JOB-001",
        )
        limit = optional_json_int(
            payload,
            "limit",
            minimum=1,
            maximum=100_000,
            error_prefix="JOB-001",
        )
        force_recompute = json_bool(
            payload,
            "force_recompute",
            default=str(payload.get("selection_mode", "pending")) == "force_all",
            error_prefix="JOB-001",
        )
    except JsonScalarError as exc:
        return {"message": str(exc)}, 400
    selection_mode = str(payload.get("selection_mode", "pending"))
    if selection_mode not in {"pending", "stale_only", "force_all"}:
        return {"message": "不支援的選片模式"}, 400
    if selection_mode == "force_all" and str(g.user["role"]) != "administrator":
        return {"message": "force_all 僅限管理員"}, 403
    try:
        strategy = normalize_analysis_strategy(payload.get("strategy", "single"))
    except ValueError as exc:
        return {"message": str(exc)}, 400
    if strategy != "local" and execution_mode(current_app.extensions["inktime_settings_repository"]) == "seasonal_ai":
        return {"error_code": "SEASONAL-SCOPE", "message": "歷年同期模式請使用同期分析頁面；全部重跑需要三階段確認。", "detail_url": "/analysis/seasonal"}, 409
    # Creating a Vision job is an explicit administrator action.  Every
    # eligible photo frozen into that job must therefore cross the Provider
    # boundary; the background top-candidate policy is for automatic runs and
    # must not silently turn most manually queued items into local_fallback.
    settings["force_ai"] = strategy != "local"
    settings["source"] = "manual-job"
    if strategy != "local" and force_recompute and payload.get("accept_additional_cost") is not True:
        return {"error_code": "VLM-RECOMPUTE-CONFIRM",
                "message": "強制重新分析會再次送圖並產生額外費用；必須明確確認，否則沿用既有結果。"}, 400
    if execution_mode(current_app.extensions["inktime_settings_repository"]) == "disabled":
        return {
            "error_code": "ANALYSIS-DISABLED",
            "message": "目前分析執行模式為完全停用，不會建立新的分析工作。",
        }, 409
    try:
        plan, _ = _analysis_plan(strategy)
    except ValueError as exc:
        return {"error_code": "VLM-001", "message": str(exc)}, 409
    analysis_fingerprint = stored_analysis_fingerprint(plan)
    idempotency_key = scoped_idempotency_key("analysis", str(g.user["id"]), request.headers.get("Idempotency-Key"))
    idempotency_fingerprint = (
        request_fingerprint(
            {
                "name": str(payload.get("name", "分析工作")),
                "strategy": strategy,
                "settings": settings,
                "budget_limit": budget,
                "limit": limit,
                "photo_ids": payload.get("photo_ids"),
                "selection_mode": selection_mode,
                "analysis_fingerprint": analysis_fingerprint,
                "force_recompute": force_recompute,
                "analysis_spec": plan,
            }
        )
        if idempotency_key
        else None
    )
    try:
        job_id = _service().create_analysis_job(
            name=str(payload.get("name", "分析工作")),
            strategy=strategy,
            settings=settings,
            created_by=g.user["id"],
            budget_limit=budget,
            limit=limit,
            photo_ids=payload.get("photo_ids"),
            selection_mode=selection_mode,
            analysis_fingerprint=analysis_fingerprint,
            force_recompute=force_recompute,
            analysis_spec=plan,
            dedupe_key=idempotency_key,
            request_fingerprint=idempotency_fingerprint,
        )
    except ValueError as exc:
        if str(exc) == "IDEMPOTENCY_CONFLICT":
            return {"error_code": "IDEMPOTENCY_CONFLICT", "message": str(exc)}, 409
        return {"message": str(exc)}, 409
    return {"id": job_id, "detail_url": f"/jobs/{job_id}"}, 201


@bp.post("/api/v1/jobs/selection-preview")
@administrator_required
def selection_preview():
    payload = _payload()
    if "photo_ids" in payload:
        ids = payload["photo_ids"]
        if not isinstance(ids, list) or not 1 <= len(ids) <= 100_000 or any(not isinstance(v, str) or not v.strip() for v in ids):
            return {"message": "photo_ids 必須是非空文字清單"}, 400
    if payload.get("photo_ids") is not None and payload.get("limit") is not None:
        return {"message": "指定照片清單與張數上限請擇一使用"}, 400
    mode = str(payload.get("selection_mode", "pending"))
    if mode not in {"pending", "stale_only", "force_all"}:
        return {"message": "不支援的選片模式"}, 400
    try:
        limit = optional_json_int(
            payload,
            "limit",
            minimum=1,
            maximum=100_000,
            error_prefix="JOB-001",
        )
    except JsonScalarError as exc:
        return {"message": str(exc)}, 400
    try:
        strategy = normalize_analysis_strategy(payload.get("strategy", "single"))
    except ValueError as exc:
        return {"message": str(exc)}, 400
    if execution_mode(current_app.extensions["inktime_settings_repository"]) == "disabled":
        return {
            "error_code": "ANALYSIS-DISABLED",
            "message": "目前分析執行模式為完全停用，不會建立新的分析工作。",
        }, 409
    try:
        _plan, _ = _analysis_plan(strategy)
    except ValueError as exc:
        return {"error_code": "VLM-001", "message": str(exc)}, 409
    preview = _repository().selection_preview(
        photo_ids=payload.get("photo_ids"),
        analysis_fingerprint=stored_analysis_fingerprint(_plan),
        alternate_analysis_fingerprint=fingerprint(_plan),
        selection_mode=mode,
        limit=limit,
    )
    estimate = _estimate_plan(int(preview["limited_to"]), strategy, _plan)
    return {
        **preview,
        "image_calls": estimate["image_calls"],
        "estimated_stage_one": estimate["stage_one_photos"],
        "estimated_stage_two": estimate["stage_two_photos"],
        "estimated_cost": estimate["average_cost"],
        "cost_estimate": estimate,
    }


@bp.post("/api/v1/jobs/<job_id>/<action>")
@administrator_required
def control_job(job_id: str, action: str):
    job = _job_or_404(job_id)
    if action in {"retry-failed", "retry-failed-current"} and job["kind"] == "analysis_batch":
        return {"message": "請至 Batch 頁核對原分片與費用後再決定是否重送", "detail_url": "/analysis/batches"}, 409
    if action == "retry-failed" and json.loads(job["settings_json"]).get("seasonal_analysis"):
        return {"message": "同期分析失敗項目請至同期分析頁面逐張確認重試", "detail_url": "/analysis/seasonal"}, 409
    if action == "retry-failed-current":
        payload = _payload()
        if payload.get("accept_additional_cost") is not True:
            return {
                "error_code": "VLM-RECOMPUTE-CONFIRM",
                "message": "改用目前模型會建立新的模型請求；必須確認可能再次計費。",
            }, 400
        if json.loads(job["settings_json"]).get("seasonal_analysis"):
            return {"message": "同期分析失敗項目請至同期分析頁面逐張確認重試", "detail_url": "/analysis/seasonal"}, 409
        try:
            strategy = normalize_analysis_strategy(job["strategy"])
            plan, _ = _analysis_plan(strategy)
            retry_result = _service().retry_failed_with_current_plan(
                job_id,
                analysis_spec=plan,
                created_by=str(g.user["id"]),
            )
            if retry_result["created"]:
                _service().start(str(retry_result["id"]))
            elif retry_result["status"] == "pending":
                _service().start(str(retry_result["id"]))
        except (InvalidJobTransition, AnalysisReservationConflict) as exc:
            return {"error_code": exc.code, "message": str(exc)}, 409
        except ValueError as exc:
            return {"error_code": "VLM-001", "message": str(exc)}, 409
        return {
            "status": "ok",
            "id": retry_result["id"],
            "affected": retry_result["affected"],
            "created": retry_result["created"],
            "detail_url": f"/jobs/{retry_result['id']}",
        }, 201 if retry_result["created"] else 200
    actions = {
        "start": _service().start,
        "pause": _service().pause,
        "resume": _service().resume,
        "cancel": _service().cancel,
        "retry-failed": _service().retry_failed,
    }
    function = actions.get(action)
    if function is None:
        abort(404)
    try:
        action_result = function(job_id)
        if action == "retry-failed":
            if not isinstance(action_result, int) or action_result < 1:
                raise InvalidJobTransition("沒有可重跑的失敗項目")
            _service().start(job_id)
    except (InvalidJobTransition, AnalysisReservationConflict) as exc:
        return {"error_code": exc.code, "message": str(exc)}, 409
    return {"status": "ok", "affected": action_result if isinstance(action_result, int) else None}


@bp.get("/api/v1/jobs/<job_id>")
@login_required
def job_status(job_id: str):
    job = _job_or_404(job_id)
    total_pages = max(1, math.ceil(int(job["total_items"] or 0) / JOB_ITEM_PAGE_SIZE))
    page = min(max(1, request.args.get("page", 1, type=int)), total_pages)
    items = _repository().list_items(
        job_id,
        limit=JOB_ITEM_PAGE_SIZE,
        offset=(page - 1) * JOB_ITEM_PAGE_SIZE,
    )
    view = _job_status_view(job)
    result = _first_item_result(items)
    error_code = items[0]["error_code"] if items else None
    response = {
        "id": str(job["id"]),
        "kind": str(job["kind"]),
        "status": str(job["status"]),
        "completed_items": int(job["completed_items"]),
        "failed_items": int(job["failed_items"]),
        "total_items": int(job["total_items"]),
        "spent": float(job["spent"]),
        "budget_limit": float(job["budget_limit"]) if job["budget_limit"] is not None else None,
        "available_actions": _available_job_actions(job),
        "view": view,
        # Avoid re-aggregating the entire job every three seconds.
        **({"performance": _job_performance_view(job)}
           if job["kind"] == "analysis" and job["status"] in {
               "completed", "completed_with_errors", "failed", "cancelled", "budget_exceeded"
           } else {}),
        "page": page,
        "total_pages": total_pages,
        "items": [
            {
                "id": str(item["id"]),
                "photo_id": str(item["photo_id"]) if item["photo_id"] is not None else None,
                "status": str(item["status"]),
                "stage": str(item["stage"]),
                "attempts": int(item["attempts"]),
                "error_code": str(item["error_code"]) if item["error_code"] is not None else None,
                "error_message": str(item["error_message"]) if item["error_message"] is not None else None,
                **_job_item_view(item, job["kind"]),
            }
            for item in items
        ],
        "result": result,
        "error_code": error_code,
    }
    return response


@bp.post("/api/v1/jobs/estimate")
@administrator_required
def estimate_job():
    payload = _payload()
    try:
        photo_count = json_int(
            payload,
            "photo_count",
            default=0,
            minimum=0,
            maximum=1_000_000,
            error_prefix="JOB-001",
        )
    except JsonScalarError as exc:
        return {"message": str(exc)}, 400
    try:
        strategy = normalize_analysis_strategy(payload.get("strategy", "single"))
    except ValueError as exc:
        return {"message": str(exc)}, 400
    try:
        plan, _ = _analysis_plan(strategy)
    except ValueError as exc:
        return {"message": str(exc)}, 409
    return _estimate_plan(photo_count, strategy, plan)


@bp.get("/api/v1/jobs/<job_id>/export")
@login_required
def export_job(job_id: str):
    _job_or_404(job_id)

    def generate():
        yield '{"job_id":' + json.dumps(job_id) + ',"items":['
        offset = 0
        first = True
        while True:
            rows = _repository().list_items(job_id, limit=500, offset=offset)
            if not rows:
                break
            for row in rows:
                if not first:
                    yield ","
                first = False
                yield json.dumps(dict(row), ensure_ascii=False)
            offset += len(rows)
        yield "]}"

    return Response(
        stream_with_context(generate()),
        mimetype="application/json",
        headers={"Content-Disposition": f'attachment; filename="inktime-job-{job_id}.json"'},
    )
