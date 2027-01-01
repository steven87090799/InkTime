from __future__ import annotations

import json
import math
import threading
from pathlib import Path
from urllib.parse import urlencode

from flask import Blueprint, abort, current_app, g, render_template, request, send_file

from inktime.app.core.json_values import (
    JsonScalarError,
    json_bool,
    json_object_payload,
    reject_unknown_fields,
)
from inktime.app.core.idempotency import (
    grouped_idempotency_key,
    request_fingerprint,
    scoped_idempotency_key,
)
from inktime.app.api.photo_derivatives import photo_derivative_response
from inktime.app.core.paths import UnsafePathError, safe_join
from inktime.app.domain.analysis.schema import ALLOWED_TYPES
from inktime.app.domain.photos.preprocessing import exif_for_display
from inktime.app.repositories.photo_locations import PhotoLocationRepository
from inktime.app.domain.analysis.plan import stored_analysis_fingerprint, fingerprint
from inktime.app.domain.analysis.execution_mode import execution_mode, permits_automatic_ai, permits_manual_ai
from inktime.app.domain.analysis.scoring import (
    LOCAL_QUALITY_SCORE_KIND,
    SEMANTIC_SCORE_KIND,
    SPECIAL_BONUSES,
    resolve_score_kind,
    score_band,
)
from inktime.app.domain.photos.quality_policy import (
    evaluate_local_quality,
    local_candidate_score,
)
from inktime.app.web.access import administrator_required, login_required
from inktime.app.domain.photos.orientation import original_exif_orientation, resolve_effective_orientation
from inktime.app.repositories.analysis_history import display_analysis_order_sql, historical_model_sql
from inktime.app.services.usage_periods import usage_periods
from inktime.app.services.photo_scan_overview import photo_scan_overview


bp = Blueprint("photos", __name__)
PHOTO_PAGE_SIZE = 200
IDEMPOTENCY_RESERVATION_LEASE_SECONDS = 60
IDEMPOTENCY_RESERVATION_HEARTBEAT_SECONDS = 10.0


def _repository():
    return current_app.extensions["inktime_photo_repository"]


def _payload() -> dict:
    return json_object_payload(request, maximum_bytes=256 * 1024, error_prefix="IMG-004")


def _batch_photo_ids(payload: dict) -> list[str]:
    values = payload.get("photo_ids", [])
    if not isinstance(values, list) or len(values) > 500 or any(not isinstance(value, str) for value in values):
        abort(400, description="IMG-004 每次手動操作請提供最多 500 張照片；不會截斷或漏送，完整照片庫請使用補齊工作")
    return list(dict.fromkeys(values))


def _ai_job_error(exc: ValueError) -> dict:
    code = "IDEMPOTENCY_CONFLICT" if str(exc) == "IDEMPOTENCY_CONFLICT" else "VLM-008"
    return {"error_code": code, "message": str(exc)}


def _build_analysis_plan(settings, strategy: str, *, photo_ids: list[str] | None = None) -> dict:
    provider_route = current_app.extensions["inktime_provider_service"].usable_route_snapshot()
    if not provider_route and not (photo_ids and _repository().have_saved_model_evidence(photo_ids)):
        raise ValueError("目前沒有已啟用且設定完整的 Vision Provider")
    return current_app.extensions["inktime_analysis_service"].build_plan(
        strategy=strategy,
        provider_route=provider_route,
        scoring_profile_id=str(current_app.extensions["inktime_scoring_repository"].current()["id"]),
    )


def _queue_ai(
    photo_ids: list[str],
    *,
    created_by: str,
    name: str,
    force_ai: bool = False,
    idempotency_key: str | None = None,
    idempotency_scope: str = "photo-ai",
    analysis_plan: dict | None = None,
    frozen_photo_ids: bool = False,
    expected_hashes: dict | None = None,
) -> dict:
    settings = current_app.extensions["inktime_settings_repository"]
    mode = execution_mode(settings)
    if mode == "seasonal_ai":
        raise ValueError("歷年同期模式請從「分析工作 → 歷年同期分析進度」補齊資料或逐張確認重試")
    if (force_ai and not permits_manual_ai(mode)) or (not force_ai and not permits_automatic_ai(mode)):
        raise ValueError("AI 模式目前為關閉；不會建立模型工作")
    if not photo_ids:
        raise ValueError("沒有可送入 AI 的照片")
    daily_limit = int(settings.get("analysis.ai_daily_photo_limit", 50))
    if not force_ai and _repository().ai_limit_reached(
        daily_limit=daily_limit,
        monthly_limit=int(settings.get("analysis.ai_monthly_photo_limit", 500)),
        periods=usage_periods(str(settings.get("general.timezone", "Asia/Taipei"))),
    ):
        raise ValueError("已達 AI 每日或每月照片上限；目前會保留本機選片結果")
    selected = (
        list(dict.fromkeys(photo_ids))
        if force_ai or frozen_photo_ids
        else _repository().active_eligible_requested_ids(photo_ids, limit=daily_limit or len(photo_ids))
    )
    if not selected:
        raise ValueError("沒有符合資格且可送入 AI 的照片")
    selected = _repository().active_eligible_requested_ids(selected, limit=len(selected))
    if not selected:
        raise ValueError("已排除的照片禁止送入 AI；請先明確恢復照片，再執行分析")
    strategy = str(settings.get("analysis.strategy", "single"))
    plan = analysis_plan if analysis_plan is not None else _build_analysis_plan(settings, strategy, photo_ids=selected)
    idempotency_key_value = scoped_idempotency_key(idempotency_scope, created_by, idempotency_key)
    idempotency_fingerprint = (
        request_fingerprint(
            {
                "name": name,
                "strategy": strategy,
                "photo_ids": selected,
                "expected_hashes": expected_hashes,
                "force_ai": force_ai,
                "analysis_fingerprint": fingerprint(plan),
                "analysis_spec": plan,
            }
        )
        if idempotency_key_value
        else None
    )
    job_id = current_app.extensions["inktime_job_service"].create_analysis_job(
        name=name,
        strategy=strategy,
        settings={"force_ai": force_ai, "source": "manual-photo-analysis" if force_ai else "ai-mode"},
        created_by=created_by,
        budget_limit=None,
        photo_ids=selected,
        priority=2,
        dedupe_key=idempotency_key_value,
        request_fingerprint=idempotency_fingerprint,
        expected_hashes=expected_hashes,
        analysis_fingerprint=stored_analysis_fingerprint(plan),
        force_recompute=False,
        analysis_spec=plan,
    )
    return {
        "id": job_id,
        "queued": len(selected),
        "screenshot_excluded": 0,
        "detail_url": f"/jobs/{job_id}",
    }


@bp.get("/photos")
@login_required
def photos_page():
    search_parameters = {
        "query": request.args.get("q", "").strip(),
        "status": request.args.get("status", "").strip(),
        "photo_type": request.args.get("type", "").strip(),
        "minimum_score": request.args.get("score", type=float),
        "duplicate_only": request.args.get("duplicates") == "1",
    }
    requested_page = max(1, request.args.get("page", 1, type=int))
    rows, total = _repository().search(
        **search_parameters,
        limit=PHOTO_PAGE_SIZE,
        offset=(requested_page - 1) * PHOTO_PAGE_SIZE,
        clamp_page=True,
    )
    total_pages = max(1, math.ceil(total / PHOTO_PAGE_SIZE))
    page = min(requested_page, total_pages)
    offset = (page - 1) * PHOTO_PAGE_SIZE
    settings = current_app.extensions["inktime_settings_repository"]
    quality_settings = {
        key: settings.get(key, default)
        for key, default in (
            ("analysis.prefilter_enabled", True),
            ("analysis.prefilter_screenshots", True),
            ("analysis.prefilter_low_quality", True),
            ("analysis.prefilter_sensitivity", "conservative"),
            ("analysis.e6_prefilter_enabled", True),
            ("analysis.e6_min_score", 25),
        )
    }
    exclusion_labels = {
        "screenshot": "截圖",
        "document_or_receipt": "文件或收據",
        "severe_blur": "嚴重模糊／失焦",
        "resolution_too_low": "解析度過低",
        "tiny_nearly_blank": "近乎空白",
        "extreme_exposure_low_contrast": "極端曝光／低對比",
        "e6_below_threshold": "E6 適合度過低",
        "sexualized_content": "偏色情／性感內容",
        "explicit_nudity": "成人裸露",
        "female_glamour_portrait": "女性單人寫真",
        "adult_media_cover": "AV／成人媒體封面",
        "commercial_model_photo": "商業模特照",
        "document_record": "文件／紀錄照片",
        "orientation_unverified": "照片方向待確認",
        "display_risk_uncertain": "顯示內容分類待確認",
    }
    photos = []
    for stored_row in rows:
        photo = dict(stored_row)
        score_kind = str(photo.get("score_kind") or "")
        ranking_score = (
            photo.get("ranking_score")
            if score_kind == SEMANTIC_SCORE_KIND and photo.get("schema_version") in {4, 5, 6}
            else None
        )
        e6_score = photo.get("e6_score")
        quality = evaluate_local_quality(photo, settings=quality_settings)
        stored_exclusion = str(photo.get("exclusion_status") or "eligible")
        hard_excluded = (
            not bool(photo.get("eligible", True))
            or quality["decision"] == "auto_excluded"
            or stored_exclusion in {"auto_excluded", "manually_excluded"}
        )
        photo["quality_decision"] = quality["decision"]
        photo["quality_reason"] = str(quality["primary_reason"])
        if ranking_score is not None and not hard_excluded and photo.get("local_features_status") == "complete":
            photo["raw_ranking_score"] = round(float(ranking_score), 1)
            photo["score_band"] = score_band(float(ranking_score))
        photo["selection_score"] = None
        photo["model_score"] = round(float(ranking_score), 1) if ranking_score is not None else None
        photo["e6_display_score"] = round(float(e6_score), 1) if e6_score is not None else None
        photo["score_kind"] = score_kind
        photo["local_quality_score"] = None
        if hard_excluded:
            reason = str(photo.get("reject_reason") or quality["primary_reason"])
            photo.pop("score_band", None)
            pending_review = stored_exclusion == "pending_review"
            photo["selection_status_label"] = "待確認" if pending_review else "已排除"
            status_reason = (
                f"待人工確認：{exclusion_labels.get(reason, reason)}（判斷尚未確定）"
                if pending_review else f"已排除：{exclusion_labels.get(reason, reason)}"
            )
            photo["total_score"] = 0.0
            photo["selection_score"] = 0.0
            if score_kind != SEMANTIC_SCORE_KIND and str(photo.get("local_features_status") or "") == "complete":
                photo["score_kind"] = LOCAL_QUALITY_SCORE_KIND
                photo["local_quality_score"] = local_candidate_score(photo, evaluation=quality)
                photo["total_score_source"] = f"本機候選品質（{status_reason}）"
            else:
                photo["total_score_source"] = status_reason
        elif ranking_score is not None and photo.get("local_features_status") != "complete":
            photo["total_score"] = None
            photo["total_score_source"] = "等待本機品質檢查完成"
        elif ranking_score is not None:
            photo["total_score"] = round(float(ranking_score), 1)
            photo["selection_score"] = photo["total_score"]
            photo["total_score_source"] = "AI 選片分"
        elif score_kind == LOCAL_QUALITY_SCORE_KIND or str(photo.get("local_features_status") or "") == "complete":
            photo["local_quality_score"] = (
                round(float(photo.get("local_score")), 2)
                if photo.get("local_score") is not None
                else local_candidate_score(photo, evaluation=quality)
            )
            photo["total_score"] = photo["local_quality_score"]
            photo["selection_score"] = photo["local_quality_score"]
            photo["total_score_source"] = "本機候選品質"
            photo["score_kind"] = LOCAL_QUALITY_SCORE_KIND
        elif e6_score is not None:
            photo["total_score"] = round(float(e6_score), 1)
            photo["selection_score"] = photo["total_score"]
            photo["total_score_source"] = "E6 暫估（尚未產生本機候選品質）"
        else:
            photo["total_score"] = None
            photo["total_score_source"] = "尚未完成正式排序分析"
        photos.append(photo)

    filter_args = request.args.to_dict(flat=True)
    filter_args.pop("page", None)

    def page_url(target_page: int) -> str:
        return f"?{urlencode({**filter_args, 'page': target_page})}"

    return render_template(
        "photos.html",
        photos=photos,
        total=total,
        page=page,
        page_size=PHOTO_PAGE_SIZE,
        total_pages=total_pages,
        range_start=offset + 1 if photos else 0,
        range_end=offset + len(photos),
        previous_url=page_url(page - 1) if page > 1 else None,
        next_url=page_url(page + 1) if page < total_pages else None,
        filter_args=filter_args,
        scan=photo_scan_overview(
            photos=_repository(),
            jobs=current_app.extensions["inktime_job_repository"],
            schedules=current_app.extensions["inktime_schedule_repository"],
            photo_dir=current_app.config["INKTIME_PHOTO_DIR"],
            timezone=str(current_app.extensions["inktime_settings_repository"].get("general.timezone")),
        ),
    )


@bp.get("/photos/excluded")
@login_required
def excluded_photos_page():
    filters = {
        "reason": request.args.get("reason", "").strip(),
        "year": request.args.get("year", "").strip(),
        "folder": request.args.get("folder", "").strip(),
        "kind": request.args.get("kind", "").strip(),
        "origin": request.args.get("origin", "").strip(),
    }
    try:
        page = max(1, min(int(request.args.get("page", 1)), 100000))
    except ValueError:
        page = 1
    repository = _repository()
    rows = [dict(row) for row in repository.search_exclusions(**filters, limit=201, offset=(page - 1) * 200)]
    has_next = len(rows) > 200
    rows = rows[:200]
    allowed_ids = set(repository.active_eligible_requested_ids([row["id"] for row in rows], limit=200))
    for row in rows:
        row["ai_blocked"] = row["id"] not in allowed_ids
    reasons = repository.exclusion_reasons()
    if filters["reason"] and filters["reason"] not in reasons:
        reasons = sorted([*reasons, filters["reason"]])
    return render_template("excluded_photos.html", photos=rows, filters=filters, reasons=reasons, page=page, has_next=has_next)


@bp.post("/api/v1/photos/<photo_id>/exclusion")
@administrator_required
def change_exclusion(photo_id: str):
    payload = _payload()
    try:
        reapply_rules = json_bool(
            payload,
            "reapply_rules",
            default=False,
            error_prefix="IMG-004",
        )
        photo = _repository().set_exclusion(
            photo_id,
            action=str(payload.get("action", "")),
            changed_by=str(g.user["id"]),
            reapply_rules=reapply_rules,
        )
    except KeyError:
        abort(404)
    except (JsonScalarError, ValueError) as exc:
        abort(400, description=f"IMG-004 {exc}")
    return {"status": "ok", "photo": photo}


@bp.post("/api/v1/photos/<photo_id>/upload-privacy")
@administrator_required
def change_upload_privacy(photo_id: str):
    payload = _payload()
    try:
        reject_unknown_fields(payload, {"never_upload"}, error_prefix="IMG-005")
        value = json_bool(payload, "never_upload", required=True, error_prefix="IMG-005")
        privacy = _repository().set_upload_privacy(photo_id, never_upload=value, changed_by=str(g.user["id"]))
    except KeyError:
        abort(404)
    except JsonScalarError as exc:
        abort(400, description=str(exc))
    return {"status": "ok", "photo": privacy}


@bp.post("/api/v1/photos/exclusions/batch")
@administrator_required
def change_exclusions_batch():
    payload = _payload()
    photo_ids = _batch_photo_ids(payload)
    action = str(payload.get("action", ""))
    if not photo_ids or action not in {"restore", "exclude", "favorite", "candidate", "reanalyze"}:
        abort(400, description="IMG-004 批次操作不合法")
    try:
        reapply_rules = json_bool(
            payload,
            "reapply_rules",
            default=False,
            error_prefix="IMG-004",
        )
    except JsonScalarError as exc:
        abort(400, description=str(exc))
    changed = 0
    rejected = []
    for photo_id in dict.fromkeys(photo_ids):
        try:
            _repository().set_exclusion(
                photo_id,
                action=action,
                changed_by=str(g.user["id"]),
                reapply_rules=reapply_rules,
            )
            changed += 1
        except KeyError:
            rejected.append({"photo_id": photo_id, "reason": "照片不存在"})
        except ValueError as exc:
            rejected.append({"photo_id": photo_id, "reason": str(exc)})
    return {"status": "partial" if rejected else "ok", "changed": changed, "rejected": rejected}


@bp.post("/api/v1/photos/<photo_id>/ai")
@administrator_required
def queue_photo_ai(photo_id: str):
    photo = _repository().get_with_path(photo_id)
    if photo is None:
        abort(404)
    try:
        return _queue_ai(
            [photo_id],
            created_by=str(g.user["id"]),
            name="照片 AI 分析（沿用既有結果）",
            force_ai=True,
            idempotency_scope="photo-ai",
            idempotency_key=str(request.headers.get("Idempotency-Key") or "").strip()[:128] or None,
        ), 201
    except ValueError as exc:
        return _ai_job_error(exc), 409


@bp.post("/api/v1/photos/exclusions/ai")
@administrator_required
def queue_exclusions_ai():
    payload = _payload()
    photo_ids = _batch_photo_ids(payload)
    photo_ids = _repository().existing_requested_ids(photo_ids)
    try:
        return _queue_ai(
            photo_ids,
            created_by=str(g.user["id"]),
            name="照片批次 AI 分析（沿用既有結果）",
            force_ai=True,
            idempotency_scope="exclusions-ai",
            idempotency_key=str(request.headers.get("Idempotency-Key") or "").strip()[:128] or None,
        ), 201
    except ValueError as exc:
        return _ai_job_error(exc), 409


@bp.post("/api/v1/photos/ai/run")
@administrator_required
def queue_ai_mode_run():
    payload = _payload()
    settings = current_app.extensions["inktime_settings_repository"]
    execution = execution_mode(settings)
    if execution == "seasonal_ai":
        try:
            result = current_app.extensions["inktime_seasonal_analysis_service"].ensure()
            return {**result, "job_ids": [result["job_id"]] if result["job_id"] else [], "message": "已核對當期照片；已有結果沿用，失敗項目需手動重試。"}
        except ValueError as exc:
            return _ai_job_error(exc), 409
    mode = str(settings.get("analysis.ai_mode", "top_candidates"))
    if not permits_automatic_ai(execution):
        return {"error_code": "VLM-008", "message": "AI 模式目前為關閉"}, 409
    daily_limit = int(settings.get("analysis.ai_daily_photo_limit", 50))
    try:
        confirmed = json_bool(payload, "confirm", default=False, error_prefix="VLM-009")
    except JsonScalarError as exc:
        abort(400, description=str(exc))
    strategy = str(settings.get("analysis.strategy", "single"))
    try:
        analysis_plan = _build_analysis_plan(settings, strategy)
    except ValueError as exc:
        return _ai_job_error(exc), 409
    limit = int(settings.get("analysis.ai_top_n", 50)) if mode == "top_candidates" else (daily_limit or _repository().count_active_eligible())
    if mode == "full_library":
        group_by = str(payload.get("batch_by", "year"))
        if group_by not in {"year", "folder"}:
            abort(400, description="IMG-004 完整照片庫分批方式不合法")
        actor = str(g.user["id"])
        analysis_fingerprint = stored_analysis_fingerprint(analysis_plan)
        prices = {
            row["provider_id"]: current_app.extensions["inktime_provider_repository"].pricing(row["provider_id"])
            for row in analysis_plan["provider_route"]
        }
        monthly = int(settings.get("analysis.ai_monthly_photo_limit", 500))
        periods = usage_periods(str(settings.get("general.timezone", "Asia/Taipei")))
        with _repository().database.session() as connection:
            limit = _repository().available_slots(connection, periods, daily_limit, monthly)
        identities, skipped, scope_info = {}, {}, {}
        offset = payload.get("offset", 0)
        if type(offset) is not int or not 0 <= offset <= 2**63 - 1:
            abort(400, description="IMG-004 接續位置不合法")
        pricing_fp = request_fingerprint({"plan": analysis_plan, "prices": prices})

        def enumerate_scope():
            groups = _repository().eligible_photo_batches(
                group_by=group_by, limit=limit, identities=identities, skipped=skipped,
                scope_info=scope_info, offset=offset,
            )
            signature = request_fingerprint({
                "actor": actor, "pricing_fp": pricing_fp, "batch_by": group_by,
                "offset": offset, "identities": identities, "groups": groups, "strategy": strategy,
            })
            return groups, signature

        def confirmation(signature):
            return {
                "error_code": "VLM-009", "confirmation_id": signature, "skipped": skipped,
                "message": "請核對目前範圍、模型及費率，確認時一併送回 confirmation_id",
                "photos": len(identities), **scope_info,
                "estimate": current_app.extensions["inktime_job_service"].estimate(len(identities), strategy),
                "confirmation_required": True,
            }, 409

        requested = payload.get("confirmation_id")
        if not confirmed or not isinstance(requested, str) or len(requested) != 64:
            return confirmation(enumerate_scope()[1])
        request_key = (request.headers.get("Idempotency-Key") or "").strip() or requested
        request_scope = scoped_idempotency_key("ai-mode-run/full-library-request", actor, request_key)
        job_repository = current_app.extensions["inktime_job_repository"]
        request_fp = request_fingerprint({
            "confirmation_id": requested, "batch_by": group_by, "pricing_fp": pricing_fp,
            "offset": offset, "strategy": strategy,
        })
        if request_key:
            try:
                # Reserve the request before touching the potentially expensive
                # library enumeration.  Only the durable reservation owner may
                # freeze the snapshot; concurrent callers either reuse a frozen
                # snapshot or retry while the owner is still enumerating.
                existing = job_repository.reserve_idempotent_request(
                    request_scope,
                    request_fp,
                    lease_seconds=IDEMPOTENCY_RESERVATION_LEASE_SECONDS,
                )
            except ValueError as exc:
                return _ai_job_error(exc), 409
            if existing is not None and str(existing["status"]) == "completed":
                return json.loads(str(existing["response_json"] or "{}")), 201

            try:
                snapshot = json.loads(str(existing["request_snapshot_json"] or "{}"))
            except json.JSONDecodeError as exc:
                raise ValueError("IDEMPOTENCY_LEDGER_INVALID") from exc
            has_frozen_snapshot = (
                isinstance(snapshot, dict)
                and isinstance(snapshot.get("batches"), list)
                and isinstance(snapshot.get("analysis_spec"), dict)
            )
            if not has_frozen_snapshot:
                if not bool(existing.get("reservation_owner")):
                    return {
                        "error_code": "IDEMPOTENCY_IN_PROGRESS",
                        "message": "相同 Idempotency-Key 的完整照片庫請求正在建立固定選片；請稍後重試",
                    }, 409
                reservation_token = str(existing.get("reservation_token") or "")
                heartbeat_stop = threading.Event()
                heartbeat_lost = threading.Event()

                def renew_reservation() -> None:
                    while not heartbeat_stop.wait(IDEMPOTENCY_RESERVATION_HEARTBEAT_SECONDS):
                        try:
                            renewed = job_repository.renew_idempotent_request(
                                request_scope,
                                request_fp,
                                reservation_token,
                                lease_seconds=IDEMPOTENCY_RESERVATION_LEASE_SECONDS,
                            )
                        except Exception:
                            renewed = False
                        if not renewed:
                            heartbeat_lost.set()
                            return

                heartbeat = threading.Thread(
                    target=renew_reservation,
                    name="inktime-idempotency-reservation-heartbeat",
                    daemon=True,
                )
                heartbeat.start()
                try:
                    batches, signature = enumerate_scope()
                    if requested != signature or not identities:
                        job_repository.discard_unfrozen_request(request_scope, request_fp, reservation_token)
                        if requested != signature:
                            return confirmation(signature)
                        return {"error_code": "VLM-009", "message": "沒有可排入的照片或張數額度", "skipped": skipped}, 409
                    snapshot = {
                        "pricing_fp": pricing_fp,
                        "scope_info": scope_info,
                        "skipped": skipped,
                        "analysis_fingerprint": analysis_fingerprint,
                        "analysis_spec": analysis_plan,
                        "batch_by": group_by,
                        "batches": [
                            {"group": str(group), "photo_ids": ids,
                             "hashes": {pid: identities[pid] for pid in ids}}
                            for group, ids in batches
                        ],
                    }
                    if heartbeat_lost.is_set() or not job_repository.renew_idempotent_request(
                        request_scope,
                        request_fp,
                        reservation_token,
                        lease_seconds=IDEMPOTENCY_RESERVATION_LEASE_SECONDS,
                    ):
                        raise ValueError("IDEMPOTENCY_RESERVATION_LOST")
                    existing = job_repository.freeze_idempotent_request(
                        request_scope,
                        request_fp,
                        reservation_token,
                        snapshot,
                        lease_seconds=IDEMPOTENCY_RESERVATION_LEASE_SECONDS,
                    )
                except ValueError as exc:
                    return _ai_job_error(exc), 409
                finally:
                    heartbeat_stop.set()
                    heartbeat.join(timeout=max(1.0, IDEMPOTENCY_RESERVATION_HEARTBEAT_SECONDS * 2))
            if str(existing["status"]) == "completed":
                return json.loads(str(existing["response_json"] or "{}")), 201
            snapshot = json.loads(str(existing["request_snapshot_json"] or "{}"))
            frozen_batches = snapshot.get("batches") if isinstance(snapshot, dict) else None
            stored_plan = snapshot.get("analysis_spec") if isinstance(snapshot, dict) else None
            if not isinstance(frozen_batches, list) or not isinstance(stored_plan, dict):
                raise ValueError("IDEMPOTENCY_LEDGER_INVALID")
            if snapshot.get("pricing_fp") != pricing_fp:
                return {"message": "通道或價格已變更，請重新估算"}, 409
            if not existing.get("reservation_owner"):
                return {"error_code": "IDEMPOTENCY_IN_PROGRESS", "message": "相同請求正在處理"}, 409
            owner_token = str(existing["reservation_token"])
            jobs, failures = [], []
            for batch in frozen_batches:
                if not job_repository.renew_idempotent_request(
                    request_scope, request_fp, owner_token,
                    lease_seconds=IDEMPOTENCY_RESERVATION_LEASE_SECONDS,
                ):
                    return {"error_code": "IDEMPOTENCY_RESERVATION_LOST", "message": "請稍後以相同識別碼續建"}, 409
                try:
                    if not batch.get("hashes"):
                        raise ValueError("缺少原始內容識別，請重新確認")
                    jobs.append(_queue_ai(
                        batch["photo_ids"], created_by=actor, name=f"完整照片庫 AI：{batch['group']}",
                        idempotency_scope="ai-mode-run",
                        idempotency_key=grouped_idempotency_key(request_key, batch["group"]),
                        analysis_plan=stored_plan, frozen_photo_ids=True, expected_hashes=batch["hashes"],
                    ))
                except ValueError as exc:
                    failures.append({"group": batch["group"], **_ai_job_error(exc)})
            response = {
                "jobs": jobs, "queued": sum(job["queued"] for job in jobs), "batch_by": group_by,
                **snapshot.get("scope_info", {}),
                "skipped": snapshot.get("skipped", {}), "failed": failures,
            }
            if failures:
                job_repository.release_frozen_request(request_scope, owner_token)
                return {**response, "message": "部分群組未排入，請檢查失敗原因後以相同識別碼續建"}, 409
            try:
                completed = job_repository.complete_idempotent_request(
                    request_scope, request_fp, response, reservation_token=owner_token
                )
                return json.loads(str(completed["response_json"] or "{}")), 201
            except ValueError as exc:
                return _ai_job_error(exc), 409

    selected = _repository().eligible_photo_ids(limit=limit, include_all_active=False)
    try:
        return _queue_ai(
            selected,
            created_by=str(g.user["id"]),
            name="AI 模式批次分析",
            idempotency_scope="ai-mode-run",
            idempotency_key=str(request.headers.get("Idempotency-Key") or "").strip()[:128] or None,
            analysis_plan=analysis_plan,
        ), 201
    except ValueError as exc:
        return _ai_job_error(exc), 409


@bp.get("/photos/<photo_id>")
@login_required
def photo_detail(photo_id: str):
    history_page = request.args.get("history_page", 1, type=int)
    if history_page is None or not 1 <= history_page <= 100_000:
        abort(400, description="IMG-004 歷史頁碼不合法")
    event_page = request.args.get("event_page", type=int) if "event_page" in request.args else 1
    if event_page is None or not 1 <= event_page <= 100_000:
        abort(400, description="IMG-004 處理歷史頁碼不合法")
    history_offset = (history_page - 1) * 100
    photo = _repository().get_with_path(photo_id)
    if photo is None:
        abort(404)
    try:
        photo = current_app.extensions["inktime_render_service"].ensure_photo_features(photo_id)
    except (OSError, ValueError):
        # 原檔暫時離線時仍允許查看既有中繼資料與模型結果。
        pass
    source_available = False
    retained_preview = False
    try:
        source_available = safe_join(Path(photo["root_path"]), photo["relative_path"], decode_url=False).is_file()
    except (OSError, ValueError, UnsafePathError):
        pass
    if not source_available and photo["sha256"]:
        with current_app.extensions["inktime_thumbnail_cache"].acquire_existing(str(photo["sha256"]), 1600) as cached:
            retained_preview = cached is not None
    photo_place = PhotoLocationRepository(current_app.extensions["inktime_database"]).get(photo)
    location_name = (photo_place.display_label if photo_place else "") or ("臺灣" if photo_place and photo_place.precision == "boundary" else "") or current_app.extensions["inktime_location_resolver"].resolve(
        photo["gps_lat"],
        photo["gps_lon"],
        max_distance_km=float(
            current_app.extensions["inktime_settings_repository"].get("render.location_max_distance_km", 80)
        ),
    )
    with current_app.extensions["inktime_database"].session() as connection:
        analysis_total = int(
            connection.execute(
                "SELECT COUNT(*) FROM photo_analysis WHERE photo_id=?", (photo_id,)
            ).fetchone()[0]
        )
        preferred_analysis = connection.execute(
            f"""
            SELECT a.*,v.name AS scoring_version_name,
                   {historical_model_sql()} AS is_historical_model
            FROM photo_analysis a
            LEFT JOIN scoring_rule_versions v ON v.id=a.scoring_version_id
            WHERE a.photo_id=? ORDER BY {display_analysis_order_sql()} LIMIT 1
            """,  # noqa: S608 -- ordering is generated from a fixed repository helper.
            (photo_id,),
        ).fetchone()
        latest_analyses = connection.execute(
            f"""
            SELECT a.*,v.name AS scoring_version_name,
                   {historical_model_sql()} AS is_historical_model
            FROM photo_analysis a
            LEFT JOIN scoring_rule_versions v ON v.id=a.scoring_version_id
            WHERE a.photo_id=? ORDER BY a.created_at DESC,a.id DESC LIMIT 2
            """,  # noqa: S608 -- fixed presentation predicate, no request interpolation.
            (photo_id,),
        ).fetchall()
        usage = connection.execute(
            "SELECT * FROM api_usage WHERE photo_id=? ORDER BY started_at DESC,id DESC LIMIT 101 OFFSET ?",
            (photo_id, history_offset),
        ).fetchall()
        errors = connection.execute(
            "SELECT * FROM job_errors WHERE photo_id=? ORDER BY last_seen_at DESC,id DESC LIMIT 101 OFFSET ?",
            (photo_id, history_offset),
        ).fetchall()
        event_total = connection.execute(
            "SELECT COUNT(*) FROM photo_events WHERE photo_id=?", (photo_id,)
        ).fetchone()[0]
        events = connection.execute(
            "SELECT * FROM photo_events WHERE photo_id=? ORDER BY created_at DESC,id DESC LIMIT 100 OFFSET ?",
            (photo_id, (event_page - 1) * 100),
        ).fetchall()
    analysis_rows = []
    if preferred_analysis is not None:
        analysis_rows.append(preferred_analysis)
    preferred_id = int(preferred_analysis["id"]) if preferred_analysis is not None else None
    analysis_rows.extend(
        row for row in latest_analyses if int(row["id"]) != preferred_id
    )
    analysis_rows = analysis_rows[:2]
    analyses = []
    for index, row in enumerate(analysis_rows):
        analysis = dict(row)
        try:
            analysis["types"] = json.loads(str(analysis.get("types_json") or "[]"))
        except json.JSONDecodeError:
            analysis["types"] = []
        analysis["is_preferred"] = index == 0
        analysis["stage_label"] = {
            "single": "Vision 模型分析",
            "stage_one": "Vision 第一階段",
            "stage_two": "Vision 第二階段",
            "cache": "模型快取",
            "inherited": "沿用模型結果",
            "local_fallback": "本機備援（未呼叫模型）",
            "prefilter": "本機預篩選（未呼叫模型）",
            "local": "本機分析（未呼叫模型）",
        }.get(str(analysis.get("stage") or ""), str(analysis.get("stage") or "未知階段"))
        score_kind = resolve_score_kind(
            analysis.get("score_kind"),
            provider=analysis.get("provider"),
            stage=analysis.get("stage"),
        )
        analysis["score_kind"] = score_kind
        analysis["semantic_scores_available"] = score_kind == SEMANTIC_SCORE_KIND
        analysis["origin_label"] = {
            SEMANTIC_SCORE_KIND: "AI 模型判斷",
            LOCAL_QUALITY_SCORE_KIND: "本機影像分析",
        }.get(score_kind, "歷史模型判斷" if analysis["is_historical_model"] else "歷史分析（來源不明）")
        if score_kind == SEMANTIC_SCORE_KIND and analysis.get("ranking_score") is not None:
            analysis["score_band"] = score_band(float(analysis["ranking_score"]))
            analysis["special_bonus"] = SPECIAL_BONUSES[
                max(0, min(4, int(analysis.get("effective_special_level") or 0)))
            ]
        if analysis.get("content_filter_json"):
            try:
                content_filter = json.loads(str(analysis["content_filter_json"]))
            except (TypeError, ValueError, json.JSONDecodeError):
                content_filter = {}
            if not isinstance(content_filter, dict):
                content_filter = {}
            labels = {
                "sexualized_content": "性暗示內容",
                "explicit_nudity": "成人裸露",
                "female_glamour_portrait": "女性單人寫真",
            }
            analysis["content_filter_items"] = [
                {
                    "label": labels.get(code, code),
                    "detected": bool(value.get("detected")),
                    "confidence": float(value.get("confidence", 0.0)),
                }
                for code, value in content_filter.items()
                if isinstance(value, dict)
            ]
        if score_kind == SEMANTIC_SCORE_KIND and analysis.get("schema_version") == 6:
            try:
                raw_analysis = json.loads(str(analysis.get("raw_json") or "{}"))
            except (TypeError, ValueError, json.JSONDecodeError):
                raw_analysis = {}
            if isinstance(raw_analysis, dict) and isinstance(raw_analysis.get("visible_detail"), str):
                analysis["visible_detail"] = raw_analysis["visible_detail"]
            orientation_record = raw_analysis.get("visual_orientation") if isinstance(raw_analysis, dict) else None
            if isinstance(orientation_record, dict):
                analysis["recorded_orientation"] = orientation_record
            exclusion = raw_analysis.get("display_exclusion") if isinstance(raw_analysis, dict) else None
            if isinstance(exclusion, dict):
                labels = {
                    "none": "一般照片",
                    "adult_media_cover": "AV／成人媒體封面",
                    "commercial_model_photo": "商業模特照",
                    "screenshot": "截圖",
                    "document_record": "文件／紀錄照片",
                }
                analysis["display_exclusion_label"] = labels.get(str(exclusion.get("category") or ""), "未知")
                analysis["display_exclusion_confidence"] = exclusion.get("confidence")
        if score_kind == LOCAL_QUALITY_SCORE_KIND:
            try:
                payload = json.loads(str(analysis.get("semantic_json") or "{}"))
            except (TypeError, ValueError, json.JSONDecodeError):
                payload = {}
            analysis["local_quality"] = (
                payload.get("local_quality") if isinstance(payload, dict) else None
            )
            if not isinstance(analysis["local_quality"], dict):
                analysis["local_quality"] = evaluate_local_quality(dict(photo))
            analysis["local_quality_score"] = (
                float(analysis["local_score"])
                if analysis.get("local_score") is not None
                else local_candidate_score(dict(photo), evaluation=analysis["local_quality"])
            )
        analyses.append(analysis)
    prefilter = current_app.extensions["inktime_analysis_service"].prefilter_snapshot(photo)
    orientation = resolve_effective_orientation(
        exif_orientation=original_exif_orientation(photo),
        manual_rotation_cw=photo["manual_orientation_rotation_cw"]
        if "manual_orientation_rotation_cw" in photo.keys()
        else None,
        ai_rotation_cw=photo["visual_orientation_rotation_cw"]
        if "visual_orientation_rotation_cw" in photo.keys()
        else None,
        ai_confidence=photo["visual_orientation_confidence"]
        if "visual_orientation_confidence" in photo.keys()
        else None,
        ai_ambiguous=bool(photo["visual_orientation_ambiguous"])
        if "visual_orientation_ambiguous" in photo.keys()
        else True,
    ).as_dict()
    return render_template(
        "photo_detail.html",
        photo_exif_json=exif_for_display(photo["exif_json"]),
        source_available=source_available,
        retained_preview=retained_preview,
        photo=photo,
        analyses=analyses,
        analysis_total=analysis_total,
        usage=usage[:100],
        errors=errors[:100],
        history_page=history_page,
        history_has_more=len(usage) > 100 or len(errors) > 100,
        events=events,
        event_page=event_page,
        event_total=event_total,
        allowed_types=sorted(ALLOWED_TYPES),
        location_name=location_name,
        photo_place=photo_place,
        prefilter=prefilter,
        orientation=orientation,
    )


@bp.patch("/api/v1/photos/<photo_id>")
@administrator_required
def update_photo(photo_id: str):
    payload = _payload()
    if not {"favorite", "captured_at", "types", "side_caption"} & payload.keys():
        abort(400, description="IMG-004 尚未提供照片修正欄位")
    types = None
    if "types" in payload:
        raw_types = payload["types"]
        if not isinstance(raw_types, list) or not raw_types or any(
            not isinstance(value, str) or value not in ALLOWED_TYPES for value in raw_types
        ) or len(raw_types) != len(set(raw_types)):
            abort(400, description="IMG-004 照片類型不合法")
        types = raw_types
    if "side_caption" in payload and not isinstance(payload["side_caption"], str):
        abort(400, description="side_caption 必須是文字")
    side_caption = payload["side_caption"].strip() if "side_caption" in payload else None
    if side_caption is not None and len(side_caption) > 120:
        abort(400, description="IMG-004 電子紙短文案不可超過 120 字")
    raw_date = payload.get("captured_at")
    captured_at = (str(raw_date).strip() or None) if raw_date is not None else None
    try:
        favorite = json_bool(payload, "favorite", default=False, error_prefix="IMG-004") if "favorite" in payload else None
        if ("types" in payload or "side_caption" in payload) and type(payload.get("analysis_id")) is not int:
            abort(400, description="IMG-004 缺少有效分析版本，請重新載入")
        _repository().update_manual(
            photo_id, expected_analysis_id=payload.get("analysis_id"),
            favorite=favorite,
            captured_at=captured_at,
            types=types,
            side_caption=side_caption,
            update_capture_date="captured_at" in payload,
            changed_by=str(g.user["id"]),
        )
    except KeyError:
        abort(404)
    except (JsonScalarError, ValueError) as exc:
        abort(400, description=str(exc))
    return {"status": "ok"}


@bp.get("/api/v1/photos/<photo_id>/orientation")
@login_required
def photo_orientation_status(photo_id: str):
    photo = _repository().get_with_path(photo_id)
    if photo is None:
        abort(404)
    return resolve_effective_orientation(
        exif_orientation=original_exif_orientation(photo),
        manual_rotation_cw=photo["manual_orientation_rotation_cw"]
        if "manual_orientation_rotation_cw" in photo.keys()
        else None,
        ai_rotation_cw=photo["visual_orientation_rotation_cw"]
        if "visual_orientation_rotation_cw" in photo.keys()
        else None,
        ai_confidence=photo["visual_orientation_confidence"]
        if "visual_orientation_confidence" in photo.keys()
        else None,
        ai_ambiguous=bool(photo["visual_orientation_ambiguous"])
        if "visual_orientation_ambiguous" in photo.keys()
        else True,
    ).as_dict()


@bp.put("/api/v1/photos/<photo_id>/orientation")
@administrator_required
def update_photo_orientation(photo_id: str):
    payload = _payload()
    if not isinstance(payload, dict):
        abort(400, description="IMG-004 Request Body 必須是 JSON Object")
    if "rotation_cw" not in payload:
        abort(400, description="IMG-004 缺少 rotation_cw")
    rotation = payload["rotation_cw"]
    if rotation is not None and (type(rotation) is not int or rotation not in {0, 90, 180, 270}):
        abort(400, description="IMG-004 旋轉角度不合法")
    try:
        _repository().set_manual_orientation(photo_id, rotation, str(g.user["id"]))
    except KeyError:
        abort(404)
    except ValueError as exc:
        abort(400, description=f"IMG-004 {exc}")
    return photo_orientation_status(photo_id)


@bp.patch("/api/v1/photos/<photo_id>/crop")
@administrator_required
def update_photo_crop(photo_id: str):
    payload = _payload()
    mode = str(payload.get("mode", "manual"))
    if mode not in {"auto", "manual"}:
        abort(400, description="RENDER-005 裁切模式不合法")
    try:
        if mode == "auto":
            crop = _repository().update_crop(photo_id, manual_x=None, manual_y=None)
        else:
            manual_x = payload.get("x")
            manual_y = payload.get("y")
            if manual_x is None or manual_y is None:
                raise ValueError("手動裁切必須提供 X 與 Y")
            crop = _repository().update_crop(
                photo_id,
                manual_x=float(manual_x),
                manual_y=float(manual_y),
            )
    except (TypeError, ValueError) as exc:
        abort(400, description=f"RENDER-005 {exc}")
    except KeyError:
        abort(404)
    return {"status": "ok", "mode": mode, "crop": crop}


@bp.get("/api/v1/photos/<photo_id>/image")
@login_required
def photo_image(photo_id: str):
    photo = _repository().get_with_path(photo_id)
    if photo is None:
        abort(404)
    try:
        path = safe_join(Path(photo["root_path"]), photo["relative_path"], decode_url=False)
    except UnsafePathError:
        abort(404)
    if not path.is_file():
        abort(404)
    return send_file(path, conditional=True, max_age=300)


@bp.get("/api/v1/photos/<photo_id>/thumbnail")
@login_required
def photo_thumbnail(photo_id: str):
    return photo_derivative_response(photo_id, 512)


@bp.get("/api/v1/photos/<photo_id>/preview")
@login_required
def photo_preview(photo_id: str):
    return photo_derivative_response(photo_id, 1600)


@bp.post("/api/v1/cache/clear")
@administrator_required
def clear_cache():
    cache = current_app.extensions["inktime_thumbnail_cache"]
    lookup = current_app.extensions["inktime_photo_repository"].active_hashes_for
    inventory = cache.inventory()
    result = cache.cleanup(max_bytes=0, retention_days=0, inventory=inventory,
                           active_hashes=lookup([row[4] for row in inventory]), retained_lookup=lookup)
    return {**result, "removed": result["files"]}
