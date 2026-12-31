from __future__ import annotations

from datetime import timedelta
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Any, cast
from urllib.parse import unquote

from uuid import uuid4

from flask import Blueprint, abort, current_app, g, make_response, render_template, request

from inktime.app.core.json_values import (
    JsonScalarError,
    json_int,
    json_object_payload,
    json_float,
    json_bool,
    nullable_json_int,
    nullable_json_float,
    reject_unknown_fields,
)
from inktime.app.core.logging import configure_logging
from inktime.app.providers.openai_responses import OpenAIResponsesProvider, create_vision_provider
from inktime.app.providers.openai_compatible import ProviderHTTPError
from inktime.app.providers.config import (
    PROVIDER_KINDS,
    capabilities_for,
    effective_provider_kind,
    normalize_options,
    validate_base_url,
    validate_model_id,
)
from inktime.app.repositories.settings import (
    SENSITIVE_STATUS_KEYS,
    SETTINGS_SCHEMA_VERSION,
    SETTING_DEFINITIONS,
)
from inktime.app.web.ai_readiness import ai_readiness_snapshot
from inktime.app.services.usage_periods import usage_periods
from inktime.app.services.openai_costs import openai_cost_projection
from inktime.app.web.access import administrator_required, login_required
from inktime.app.web.control_glossary import action_entries, setting_entries
from inktime.app.domain.rendering.system_presets import SYSTEM_PRESETS
from inktime.app.services.provider_contracts import run_provider_contract
from inktime.app.core.idempotency import scoped_idempotency_key, request_fingerprint
from inktime.app.providers.base import ProviderResponse, Usage
from inktime.app.repositories.billable_operations import BillableOperationRepository, UnreconciledOperationError, paid_operation_lock_name


bp = Blueprint("settings", __name__)


def _payload(error_prefix: str = "SET-002", *, maximum_bytes: int = 256 * 1024) -> dict:
    return json_object_payload(request, maximum_bytes=maximum_bytes, error_prefix=error_prefix)


@bp.get("/api/v1/settings/presets")
@login_required
def list_presets():
    return {"presets": list(SYSTEM_PRESETS.values())}


@bp.post("/api/v1/settings/presets/<key>/preview")
@administrator_required
def preview_preset(key: str):
    preset = SYSTEM_PRESETS.get(key)
    if preset is None:
        return {"error_code": "PRESET-001", "message": "找不到 Preset"}, 404
    preset_settings = cast(dict[str, Any], preset["settings"])
    repository = current_app.extensions["inktime_settings_repository"]
    changed, current, _merged = repository.prepare_updates(preset_settings, reject_control_center=True)
    compatible_profiles = set(cast(list[str], preset["compatible_panel_profiles"]))
    with current_app.extensions["inktime_database"].session() as connection:
        devices = connection.execute(
            "SELECT id,name,panel_profile FROM devices WHERE enabled=1 ORDER BY name,id"
        ).fetchall()
    compatible = [dict(row) for row in devices if str(row["panel_profile"]) in compatible_profiles]
    incompatible = [dict(row) for row in devices if str(row["panel_profile"]) not in compatible_profiles]
    return {
        "preset": preset,
        "changed_keys": list(changed),
        "unchanged_keys": [name for name in preset_settings if name not in changed],
        "affected_devices": compatible,
        "incompatible_devices": incompatible,
        "requires_new_release": bool(changed),
        "current": {name: current[name] for name in preset_settings},
    }


@bp.post("/api/v1/settings/presets/<key>/apply")
@administrator_required
def apply_preset(key: str):
    preset = SYSTEM_PRESETS.get(key)
    if preset is None:
        return {"error_code": "PRESET-001", "message": "找不到 Preset"}, 404
    preset_settings = cast(dict[str, Any], preset["settings"])
    payload = _payload("PRESET-002")
    selected = payload.get("update_existing_device_ids", [])
    if not isinstance(selected, list) or any(not isinstance(item, str) for item in selected):
        abort(400, description="PRESET-002 update_existing_device_ids 必須是裝置 ID 陣列")
    if selected and payload.get("confirm_physical_panel") is not True:
        abort(409, description="PRESET-003 更新既有裝置需要 confirm_physical_panel=true")
    compatible_profiles = set(cast(list[str], preset["compatible_panel_profiles"]))
    try:
        result = current_app.extensions["inktime_settings_mutation_service"].apply_preset_atomic(
            preset_settings,
            device_ids=selected,
            compatible_panel_profiles=compatible_profiles,
            target_panel_profile=str(preset_settings["device.default_panel_profile"]),
            changed_by=str(g.user["id"]),
            source_ip=request.remote_addr or "unknown",
            reason=f"preset:{key}",
        )
    except ValueError as exc:
        abort(409, description=str(exc))
    changed = result["changed_keys"]
    return result | {
        "preset": key,
        "changed_keys": changed,
        "unchanged_keys": [name for name in preset_settings if name not in changed],
        "incompatible_devices": [],
        "requires_new_release": bool(changed or result["changed_device_count"]),
    }


@bp.get("/settings")
@login_required
def settings_page():
    is_administrator = g.user["role"] == "administrator"
    rows = [
        row
        for row in current_app.extensions["inktime_settings_repository"].all(
            redact_sensitive=not is_administrator
        )
        if row["definition"] and not row["definition"].get("control_center")
    ]
    categories = {}
    for row in rows:
        categories.setdefault(row["category"], []).append(row)
    with current_app.extensions["inktime_database"].session() as connection:
        feature_flags = connection.execute("SELECT * FROM feature_flags ORDER BY key").fetchall()
    return render_template(
        "settings.html",
        categories=categories,
        setting_count=len(rows),
        feature_flags=feature_flags,
        history=current_app.extensions["inktime_settings_repository"].history(
            100, redact_source_ip=not is_administrator
        ),
        snapshots=current_app.extensions["inktime_settings_repository"].snapshots(30),
        deployment={
            "docker": Path("/.dockerenv").exists(),
            "port": str(current_app.extensions["inktime_runtime_config"].port),
            "data_dir": str(current_app.extensions["inktime_runtime_config"].data_dir),
            "photo_dir": str(current_app.extensions["inktime_runtime_config"].photo_dir),
            "access_log": os.environ.get("INKTIME_ACCESS_LOG", "0") == "1",
            "revision": os.environ.get("INKTIME_GIT_REVISION", "unknown"),
        },
        webhook_token_configured=current_app.extensions["inktime_notification_service"].token_configured(),
    )


@bp.get("/settings/overview")
@login_required
def settings_overview():
    from inktime.app.web.settings_report import settings_report_snapshot

    extensions = current_app.extensions
    report = settings_report_snapshot(
        extensions["inktime_settings_repository"], extensions["inktime_provider_repository"],
        extensions["inktime_provider_service"], extensions["inktime_schedule_repository"],
        extensions["inktime_device_repository"],
    )
    response = make_response(render_template("settings_overview.html", report=report))
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/help/controls")
@login_required
def control_glossary_page():
    rows = current_app.extensions["inktime_settings_repository"].all(redact_sensitive=True)
    settings = setting_entries(rows)
    actions = action_entries()
    categories = sorted({entry["category"] for entry in (*settings, *actions)})
    return render_template(
        "control_glossary.html",
        setting_entries=settings,
        action_entries=actions,
        setting_count=len(settings),
        action_count=len(actions),
        categories=categories,
    )


@bp.post("/api/v1/settings")
@administrator_required
def update_settings():
    payload = _payload()
    repository = current_app.extensions["inktime_settings_repository"]
    try:
        expected = json.loads(request.headers["X-InkTime-Setting-Revisions"]) if request.headers.get("X-InkTime-Setting-Revisions") else None
        if expected is not None and (not isinstance(expected, dict) or any(not isinstance(v, str) for v in expected.values())):
            raise ValueError("設定版本格式不合法")
        changed, current, _merged = repository.prepare_updates(payload, reject_control_center=True)
        impact = _impact(changed)
        high_risk = _confirmation_reasons(changed, current, impact)
        if high_risk and request.headers.get("X-InkTime-Confirm-Risk") != "true":
            abort(
                409,
                description="SET-007 高風險變更需要先預覽並明確確認：" + "、".join(high_risk),
            )
        result = current_app.extensions["inktime_settings_mutation_service"].update_many(
            payload,
            changed_by=g.user["id"],
            source_ip=request.remote_addr or "unknown",
            reason=_change_reason(),
            reject_control_center=True,
            expected_revisions=expected,
        )
    except PermissionError as exc:
        abort(400, description=f"SET-001 {_permission_error_message(exc)}")
    except KeyError as exc:
        abort(400, description=f"SET-001 未知設定：{exc.args[0]}")
    except (TypeError, ValueError) as exc:
        abort(409 if str(exc).startswith("CONFIG_CONFLICT") else 400, description=f"SET-002 {exc}")
    _apply_runtime_settings()
    return {"status": "ok"} | result


def _change_reason() -> str | None:
    value = request.headers.get("X-InkTime-Change-Reason")
    encoding = request.headers.get("X-InkTime-Change-Reason-Encoding")
    if encoding is None:
        return value
    if encoding != "percent-utf8":
        raise ValueError("變更原因編碼不支援")
    return unquote(value or "", encoding="utf-8", errors="strict")


def _apply_runtime_settings() -> None:
    repository = current_app.extensions["inktime_settings_repository"]
    configure_logging(settings_repository=repository)
    policy = repository.get_many(["security.session_minutes"], defaults={"security.session_minutes": 30}, fresh=True)
    current_app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(minutes=int(policy["security.session_minutes"]))


def _bounded_counts() -> dict[str, int | None]:
    database = current_app.extensions["inktime_database"]
    queries = {
        "affected_device_count": "SELECT COUNT(*) FROM devices WHERE enabled=1",
        "affected_photo_estimate": "SELECT COUNT(*) FROM photos",
        "affected_release_count": "SELECT COUNT(*) FROM releases",
    }
    result: dict[str, int | None] = {}
    with database.session() as connection:
        for key, sql in queries.items():
            try:
                row = connection.execute(sql).fetchone()
                result[key] = min(int(row[0]) if row else 0, 10_000_000)
            except Exception:
                result[key] = None
    return result


def _impact(changed: dict[str, object]) -> dict[str, object]:
    known = {key: value for key, value in changed.items() if key in SETTING_DEFINITIONS}
    definitions = [SETTING_DEFINITIONS[key] for key in known]
    changed_keys = sorted(known)
    cache_changed = any(bool(definition["cache_impact"]) for definition in definitions)
    reanalysis = any(bool(definition["reanalysis_impact"]) for definition in definitions)
    rerender = any(bool(definition["rerender_impact"]) for definition in definitions)
    counts = _bounded_counts()
    warnings = [
        f"{SETTING_DEFINITIONS[key]['label_zh_tw']}目前尚未接上 runtime 動態讀取"
        for key in known
        if not SETTING_DEFINITIONS[key]["runtime_wired"]
    ]
    if any(n is None for n in counts.values()):
        warnings.append("部分影響數量查詢失敗，缺值表示未知，請稍後重新估算。")
    if "analysis.ai_mode" in known and known["analysis.ai_mode"] == "full_library":
        warnings.append("完整照片庫 AI 分析屬高風險變更；套用前需再次確認")
    if any(
        key in known
        for key in (
            "budget.daily_stop",
            "budget.monthly_stop",
            "analysis.ai_daily_photo_limit",
            "analysis.ai_monthly_photo_limit",
        )
    ):
        warnings.append("提高預算或照片上限可能增加 Provider 成本")
    estimated_requests = counts["affected_photo_estimate"] if reanalysis else 0
    return {
        "changed_keys": changed_keys,
        "validation_errors": [],
        "warnings": warnings,
        "restart_required": any(bool(definition["restart_required"]) for definition in definitions),
        "affects_new_jobs": any(definition["effective_scope"] == "next_job" for definition in definitions),
        "cache_fingerprint_changed": cache_changed,
        "ranking_only": False,
        "reanalysis_required": reanalysis,
        "rerender_required": rerender,
        **counts,
        "estimated_ai_requests": estimated_requests,
        "estimated_cost": None,
        "estimated_cost_label": "無法估算",
        "unsupported_impacts": [
            "自動重跑過期照片",
            "裝置群組覆寫",
            "可靠 Provider 成本估算",
        ],
        "existing_releases_unchanged": any(bool(definition["rerender_impact"]) for definition in definitions),
        "release_notice": (
            "既有 Release 不會因設定修改而改變；必須建立新 Release 才會套用新渲染設定" if rerender else None
        ),
    }


def _permission_error_message(exc: PermissionError) -> str:
    key = str(exc)
    if "尚未接上 Runtime" in key:
        return key
    return f"請從評分控制中心修改：{key}"


def _confirmation_reasons(
    changed: dict[str, object],
    current: dict[str, object],
    impact: dict[str, object],
) -> list[str]:
    reasons = [
        f"{SETTING_DEFINITIONS[key]['label_zh_tw']}屬高風險設定"
        for key in changed
        if SETTING_DEFINITIONS[key]["risk"] == "high"
    ]
    if changed.get("analysis.ai_mode") == "full_library":
        reasons.append("完整照片庫 AI 分析")
    for key in (
        "analysis.ai_daily_photo_limit",
        "analysis.ai_monthly_photo_limit",
        "budget.daily_stop",
        "budget.monthly_stop",
    ):
        if key in changed and float(str(changed[key])) > max(
            float(str(current[key])) * 2, float(str(current[key])) + 1
        ):
            reasons.append(str(SETTING_DEFINITIONS[key]["label_zh_tw"]))
    if impact["cache_fingerprint_changed"]:
        reasons.append("改變 AI Cache Fingerprint")
    if "observability.activity_retention_days" in changed and int(
        str(changed["observability.activity_retention_days"])
    ) < int(str(current["observability.activity_retention_days"])):
        reasons.append("縮短重要 Activity 保留期間")
    if (impact["affected_device_count"] is None or int(str(impact["affected_device_count"])) >= 10) and any(
        SETTING_DEFINITIONS[key]["device_override_allowed"] for key in changed
    ):
        reasons.append("影響大量裝置的系統預設")
    if (impact["affected_release_count"] is None or int(str(impact["affected_release_count"])) >= 50) and impact["rerender_required"]:
        reasons.append("影響大量既有 Release 的渲染判讀")
    return list(dict.fromkeys(reasons))


@bp.post("/api/v1/settings/preview")
@administrator_required
def preview_settings():
    payload = _payload()
    repository = current_app.extensions["inktime_settings_repository"]
    try:
        changed, _current, _merged = repository.prepare_updates(payload, reject_control_center=True)
    except PermissionError as exc:
        return _impact({}) | {
            "validation_errors": [_permission_error_message(exc)],
            "valid": False,
        }
    except KeyError as exc:
        return _impact({}) | {
            "validation_errors": [f"未知設定：{exc.args[0]}"],
            "valid": False,
        }
    except (TypeError, ValueError) as exc:
        return _impact({}) | {"validation_errors": [str(exc)], "valid": False}
    impact = _impact(changed)
    reasons = _confirmation_reasons(changed, _current, impact)
    return impact | {
        "valid": True,
        "normalized_changes": changed,
        "requires_confirmation": bool(reasons),
        "confirmation_reasons": reasons,
    }


@bp.get("/api/v1/settings/snapshots")
@login_required
def list_setting_snapshots():
    return {"snapshots": current_app.extensions["inktime_settings_repository"].snapshots(100)}


@bp.get("/api/v1/settings/metadata")
@login_required
def setting_metadata():
    repository = current_app.extensions["inktime_settings_repository"]
    return {
        "schema_version": SETTINGS_SCHEMA_VERSION,
        "settings": [
            repository.public_metadata(key)
            for key, definition in SETTING_DEFINITIONS.items()
            if not definition.get("control_center")
        ],
    }


@bp.get("/api/v1/settings/snapshots/<snapshot_id>")
@login_required
def setting_snapshot(snapshot_id: str):
    try:
        snapshot = current_app.extensions["inktime_settings_repository"].snapshot(snapshot_id)
    except KeyError:
        abort(404, description="SET-004 找不到設定 Snapshot")
    changed_values = {
        str(item["key"]): item["new_value"]
        for item in snapshot["items"]
        if str(item["key"]) in SETTING_DEFINITIONS
    }
    return snapshot | {"impact": _impact(changed_values)}


@bp.post("/api/v1/settings/snapshots/<snapshot_id>/rollback-preview")
@administrator_required
def rollback_preview(snapshot_id: str):
    try:
        preview = current_app.extensions["inktime_settings_repository"].rollback_preview(snapshot_id)
    except KeyError:
        abort(404, description="SET-004 找不到設定 Snapshot")
    except ValueError as exc:
        abort(400, description=f"SET-002 {exc}")
    return preview | {"impact": _impact(preview["updates"])}


@bp.post("/api/v1/settings/snapshots/<snapshot_id>/rollback")
@administrator_required
def rollback_settings(snapshot_id: str):
    payload = _payload("SET-005")
    if payload.get("confirm") is not True:
        abort(400, description="SET-005 Rollback 需要明確確認")
    try:
        result = current_app.extensions["inktime_settings_mutation_service"].rollback(
            snapshot_id,
            preview_id=str(payload.get("preview_id") or ""),
            changed_by=g.user["id"],
            source_ip=request.remote_addr or "unknown",
            reason=str(payload.get("reason") or "") or None,
        )
    except KeyError:
        abort(404, description="SET-004 找不到設定 Snapshot")
    except ValueError as exc:
        abort(409 if str(exc).startswith("CONFIG_CONFLICT") else 400, description=f"SET-002 {exc}")
    _apply_runtime_settings()
    return {"status": "ok"} | result


def _export_document() -> dict[str, object]:
    repository = current_app.extensions["inktime_settings_repository"]
    rows = repository.all()
    settings: dict[str, object] = {}
    sensitive_status: dict[str, object] = {}
    for row in rows:
        key = str(row["key"])
        if key not in SETTING_DEFINITIONS:
            continue
        definition = SETTING_DEFINITIONS[key]
        if definition.get("control_center"):
            continue
        if not definition.get("export_allowed", True):
            sensitive_status[key] = {"configured": row["value"] not in {None, ""}}
            continue
        settings[key] = row["value"]
    return {
        "format": "inktime-settings",
        "version": SETTINGS_SCHEMA_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "application_version": current_app.config["INKTIME_VERSION"],
        "settings": settings,
        "sensitive_status": sensitive_status,
    }


@bp.get("/api/v1/settings/export")
@administrator_required
def export_settings():
    response = make_response(
        json.dumps(
            _export_document(),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )
    )
    response.headers["Content-Type"] = "application/json; charset=utf-8"
    response.headers["Content-Disposition"] = "attachment; filename=inktime-settings.json"
    response.headers["Cache-Control"] = "no-store"
    return response


def _protected_import_reason(key: str) -> str | None:
    if key in SENSITIVE_STATUS_KEYS:
        return "敏感位置、私人路徑或 Webhook URI 只能在本機個別設定，不接受一般匯入"
    if key in SETTING_DEFINITIONS and not SETTING_DEFINITIONS[key].get("runtime_wired", True):
        return "尚未接上 Runtime，僅供唯讀"
    if key in SETTING_DEFINITIONS and (
        SETTING_DEFINITIONS[key].get("control_center") or SETTING_DEFINITIONS[key].get("secret")
    ):
        return "必須由專屬控制中心或 Secret Store 管理"
    if key.startswith(
        (
            "docker.",
            "deployment.",
            "hardware.",
            "firmware.",
            "protocol.",
            "database.",
            "migration.",
            "secret.",
        )
    ):
        return "屬部署、資料庫、硬體或協議安全邊界"
    if key in {
        "security.auth_enabled",
        "security.csrf_enabled",
        "security.session_secret",
        "security.master_key",
    }:
        return "不得透過設定匯入關閉認證或變更安全密鑰"
    return None


def _import_preview(document: object, *, accepted_updates: dict | None = None) -> dict[str, object]:
    if not isinstance(document, dict):
        raise ValueError("匯入內容必須是 JSON 物件")
    if document.get("format") != "inktime-settings":
        raise ValueError("匯入格式必須是 inktime-settings")
    if document.get("version") != SETTINGS_SCHEMA_VERSION:
        raise ValueError(f"只支援設定格式版本 {SETTINGS_SCHEMA_VERSION}")
    raw_settings = document.get("settings")
    if not isinstance(raw_settings, dict):
        raise ValueError("settings 必須是 JSON 物件")
    protected_reasons = {
        str(key): reason for key in raw_settings if (reason := _protected_import_reason(str(key))) is not None
    }
    blocked_keys = sorted(protected_reasons)
    unknown_keys = sorted(set(map(str, raw_settings)) - set(SETTING_DEFINITIONS) - set(blocked_keys))
    accepted = {
        str(key): value
        for key, value in raw_settings.items()
        if str(key) in SETTING_DEFINITIONS and str(key) not in blocked_keys
    }
    repository = current_app.extensions["inktime_settings_repository"]
    if accepted_updates is not None:
        accepted_updates.update(accepted)
    changed, _current, _merged = repository.prepare_updates(accepted, reject_control_center=True)
    return {
        "valid": True,
        "unknown_keys": unknown_keys,
        "blocked_keys": blocked_keys,
        "blocked_reasons": protected_reasons,
        "skipped_keys": sorted(set(unknown_keys) | set(blocked_keys)),
        "changes": changed,
        "impact": _impact(changed),
    }


@bp.post("/api/v1/settings/import-preview")
@administrator_required
def import_preview():
    try:
        return _import_preview(_payload("SET-006", maximum_bytes=1024 * 1024))
    except (KeyError, PermissionError, TypeError, ValueError) as exc:
        abort(400, description=f"SET-006 {exc}")


@bp.post("/api/v1/settings/import")
@administrator_required
def import_settings():
    payload = _payload("SET-006", maximum_bytes=1024 * 1024)
    if payload.get("confirm") is not True:
        abort(400, description="SET-006 匯入需要明確確認")
    try:
        accepted: dict = {}
        preview = _import_preview(payload.get("document"), accepted_updates=accepted)
        result = current_app.extensions["inktime_settings_mutation_service"].update_many(
            accepted,
            changed_by=g.user["id"],
            source_ip=request.remote_addr or "unknown",
            reason=str(payload.get("reason") or "匯入設定")[:500],
            reject_control_center=True,
        )
    except (KeyError, PermissionError, TypeError, ValueError) as exc:
        abort(400, description=f"SET-006 {exc}")
    _apply_runtime_settings()
    return {"status": "ok", "preview": preview} | result


@bp.get("/providers")
@login_required
def providers_page():
    provider_repository = current_app.extensions["inktime_provider_repository"]
    provider_service = current_app.extensions["inktime_provider_service"]
    providers = [row for row in provider_repository.list() if row.get("usage_scope", "normal") == "normal"]
    analysis_model = str(
        current_app.extensions["inktime_settings_repository"].get("model.analysis_model", "gpt-4o")
    ).strip()
    for provider in providers:
        effective_model = str(provider.get("model") or "").strip() or analysis_model
        provider["effective_model"] = effective_model
        try:
            validate_model_id(
                str(provider.get("kind") or "openai_compatible"),
                effective_model,
                base_url=str(provider.get("base_url") or ""),
                required=True,
            )
        except ValueError as exc:
            provider["model_validation_error"] = str(exc)
    return render_template(
        "providers.html",
        providers=providers,
        ai_readiness=ai_readiness_snapshot(
            current_app.extensions["inktime_settings_repository"],
            provider_repository,
            provider_service,
        ),
    )


@bp.post("/api/v1/providers")
@administrator_required
def save_provider():
    payload = _payload("SET-003")
    if payload.get("id"):
        existing = current_app.extensions["inktime_provider_repository"].get(str(payload["id"]))
        if existing and existing.get("usage_scope") == "backfill":
            return {"message": "補齊專用設定請至「補齊模型資訊」頁修改"}, 409
    try:
        reject_unknown_fields(
            payload,
            {
                "id",
                "name",
                "kind",
                "base_url",
                "model",
                "api_key",
                "enabled",
                "priority",
                "supports_vision",
                "supports_batch",
                "supports_json_schema",
                "rate_limit_rpm",
                "token_limit_tpm",
                "max_concurrency",
                "timeout_seconds",
                "cooldown_seconds",
                "options",
                "expected_updated_at",
            },
            error_prefix="SET-003",
        )
    except JsonScalarError as exc:
        abort(400, description=str(exc))
    for field in ("id", "name", "kind", "base_url", "api_key"):
        if field in payload and type(payload[field]) is not str:
            abort(400, description=f"SET-003 {field} 必須是字串")
    if "model" in payload and payload["model"] is not None and type(payload["model"]) is not str:
        abort(400, description="SET-003 model 必須是字串")
    if not payload.get("base_url") or not payload.get("name"):
        abort(400, description="SET-003 Provider 名稱與 URL 不可空白")
    if type(payload["name"]) is not str or not payload["name"].strip() or len(payload["name"].strip()) > 120:
        abort(400, description="SET-003 Provider 名稱必須是 1 至 120 字元")
    requested_kind = (payload.get("kind") or "openai_compatible").strip().lower()
    if requested_kind not in PROVIDER_KINDS:
        abort(400, description=f"SET-003 不支援的 Provider kind：{requested_kind}")
    try:
        kind = effective_provider_kind(requested_kind, str(payload["base_url"]))
        options = normalize_options(kind, payload.get("options") or {})
        payload["options"] = options
        payload["kind"] = kind
        payload["base_url"] = validate_base_url(kind, str(payload["base_url"]), options)
        if "model" in payload:
            model = validate_model_id(kind, payload.get("model"), base_url=payload["base_url"])
            payload["model"] = model or None
        payload["enabled"] = json_bool(payload, "enabled", default=True, error_prefix="SET-003")
        if "supports_vision" in payload:
            payload["supports_vision"] = json_bool(payload, "supports_vision", error_prefix="SET-003")
        payload["supports_batch"] = json_bool(payload, "supports_batch", default=False, error_prefix="SET-003")
        payload["supports_json_schema"] = json_bool(
            payload, "supports_json_schema", default=True, error_prefix="SET-003"
        )
    except (ValueError, JsonScalarError) as exc:
        abort(409 if str(exc).startswith("CONFIG_CONFLICT") else 400, description=f"SET-003 {exc}")
    try:
        for field, default, minimum, maximum in (
            ("priority", 100, 1, 10_000),
            ("max_concurrency", 2, 1, 32),
            ("timeout_seconds", 120, 5, 600),
            ("cooldown_seconds", 300, 1, 86_400),
        ):
            payload[field] = json_int(
                payload,
                field,
                default=default,
                minimum=minimum,
                maximum=maximum,
                error_prefix="SET-003",
            )
        for field in ("rate_limit_rpm", "token_limit_tpm"):
            payload[field] = nullable_json_int(
                payload,
                field,
                minimum=1,
                maximum=2_147_483_647,
                error_prefix="SET-003",
            )
    except JsonScalarError as exc:
        abort(400, description=str(exc))
    try:
        from inktime.app.domain.analysis.plan import request_token_reserve
        minimum_tokens = request_token_reserve(current_app.extensions["inktime_settings_repository"])
        if payload["token_limit_tpm"] and payload["token_limit_tpm"] < minimum_tokens:
            raise ValueError(f"TPM 至少需要 {minimum_tokens} 才能容納一次請求")
        provider_id = current_app.extensions["inktime_provider_repository"].save(payload, g.user["id"])
    except (ValueError, KeyError) as exc:
        abort(409 if str(exc).startswith("CONFIG_CONFLICT") else 400, description=f"SET-003 {exc}")
    return {"id": provider_id}, 201


@bp.get("/api/v1/providers/<provider_id>/models")
@administrator_required
def openai_account_models(provider_id: str):
    config = current_app.extensions["inktime_provider_repository"].get(provider_id, include_secret=True)
    if config is None:
        abort(404)
    if config["kind"] != "openai":
        abort(400, description="此模型權限查驗僅用於 OpenAI 官方 API")
    if not config.get("api_key"):
        return {"message": "請先在服務端儲存 OpenAI API Key", "error_code": "AUTH_REQUIRED"}, 400
    provider = OpenAIResponsesProvider(
        name=config["name"], kind="openai", base_url=config["base_url"], api_key=config["api_key"],
        options=config["options"], timeout=15,
    )
    try:
        return {"models": provider.available_models(), "billing_balance": None,
                "billing_message": "需至 OpenAI Billing 查詢",
                "message": "已查詢帳戶模型清單；圖片與 Schema 能力仍須以自選的合成圖片測試確認"}
    except ProviderHTTPError as exc:
        return {"error_code": exc.code, "message": "OpenAI 模型清單查詢失敗，請核對金鑰、權限與 Billing"}, 400
    finally:
        provider.close()


@bp.post("/api/v1/providers/<provider_id>/test")
@administrator_required
def test_provider(provider_id: str):
    payload = _payload("SET-005")
    try:
        reject_unknown_fields(payload, {"level"}, error_prefix="SET-005")
    except JsonScalarError as exc:
        abort(400, description=str(exc))
    level = payload.get("level", 1)
    if type(level) is not int or level not in {1, 2, 3}:
        abort(400, description="SET-005 level 必須是 1、2 或 3")
    if level > 1:
        from inktime.app.domain.analysis.execution_mode import execution_mode, permits_manual_ai
        policy = current_app.extensions["inktime_settings_repository"].get_many(["analysis.execution_mode"], fresh=True)
        if not permits_manual_ai(execution_mode(policy)):
            abort(409, description="目前模式不允許付費測試，可使用連線檢查")
    config = current_app.extensions["inktime_provider_repository"].get(provider_id, include_secret=True)
    if config is None:
        abort(404)
    kind = effective_provider_kind(
        str(config.get("kind") or "openai_compatible"), str(config.get("base_url") or "")
    )
    provider = create_vision_provider(
        name=config["name"],
        base_url=config["base_url"],
        api_key=config.get("api_key", ""),
        kind=kind,
        provider_id=str(config["id"]),
        options=config.get("options") or {},
        pricing=current_app.extensions["inktime_provider_repository"].pricing(config["id"]),
        timeout=min(15, config["timeout_seconds"]),
        supports_json_schema=bool(config["supports_json_schema"]),
        supports_reasoning_effort=capabilities_for(
            kind, supports_json_schema=bool(config["supports_json_schema"])
        ).reasoning,
    )
    try:
        configured_model = str(config.get("model") or "").strip()
        model = configured_model or str(
            current_app.extensions["inktime_settings_repository"].get("model.analysis_model", "gpt-4o")
        ).strip()
        model = validate_model_id(
            kind,
            model,
            base_url=str(config.get("base_url") or ""),
            required=True,
        )
        provider.configured_model = model
        operations = BillableOperationRepository(current_app.extensions["inktime_database"])
        key = scoped_idempotency_key("provider-test", str(g.user["id"]),
                                     request.headers.get("Idempotency-Key") or str(uuid4()))
        resource = request_fingerprint({"provider_id": provider_id, "level": level,
                                        "model": model, "revision": config["updated_at"]})
        with operations.database.operation_lock(paid_operation_lock_name("diagnostic:" + resource)):
            operation_id, checkpoint = operations.begin("diagnostic:" + resource, str(key), reuse_completed=True,
                                                        context={"provider": provider.name, "model": model, "level": level})
            if checkpoint is not None:
                result = json.loads(checkpoint.content)
            else:
                result = run_provider_contract(
                    provider, level=level, model=model, budgets=current_app.extensions["inktime_budget_service"]
                )
                operations.save_response(operation_id, ProviderResponse(json.dumps(result), Usage(tokens_reported=False)))
                if result["ok"]:
                    operations.finish(operation_id)
    except UnreconciledOperationError as exc:
        return {"message": str(exc), "error_code": exc.code}, 409
    except (ValueError, KeyError) as exc:
        abort(409 if str(exc) == "IDEMPOTENCY_CONFLICT" else 400, description=f"SET-005 {exc}")
    finally:
        provider.close()
    return result, 200 if result["ok"] else 502


@bp.post("/api/v1/providers/<provider_id>/pricing")
@administrator_required
def save_provider_pricing(provider_id: str):
    payload = _payload("SET-004")
    try:
        reject_unknown_fields(
            payload,
            {
                "model",
                "input_per_million",
                "cached_input_per_million",
                "output_per_million",
                "batch_multiplier",
                "batch_input_per_million",
                "batch_cached_input_per_million",
                "batch_output_per_million",
                "enabled",
                "expected_pricing",
            },
            error_prefix="SET-004",
        )
        if (
            type(payload.get("model")) is not str
            or not payload["model"].strip()
            or len(payload["model"].strip()) > 200
            or any(ord(char) < 0x20 or ord(char) == 0x7f for char in payload["model"])
        ):
            abort(400, description="SET-004 model 必須是 1 至 200 字元")
        payload["model"] = payload["model"].strip()
        for field in ("input_per_million", "cached_input_per_million", "output_per_million"):
            payload[field] = json_float(
                payload,
                field,
                minimum=0,
                maximum=1_000_000,
                error_prefix="SET-004",
            )
        payload["batch_multiplier"] = json_float(
            payload,
            "batch_multiplier",
            default=0.5,
            minimum=0,
            maximum=10,
            error_prefix="SET-004",
        )
        for field in (
            "batch_input_per_million",
            "batch_cached_input_per_million",
            "batch_output_per_million",
        ):
            payload[field] = nullable_json_float(
                payload,
                field,
                minimum=0,
                maximum=1_000_000,
                error_prefix="SET-004",
            )
        payload["enabled"] = json_bool(payload, "enabled", default=True, error_prefix="SET-004")
        reconciliation = current_app.extensions["inktime_provider_repository"].save_pricing(provider_id, payload)
    except (JsonScalarError, ValueError) as exc:
        abort(409 if str(exc).startswith("CONFIG_CONFLICT") else 400, description=f"SET-004 {exc}")
    except KeyError:
        abort(404)
    return {"status": "ok", "provider_id": provider_id, "model": payload["model"], **reconciliation}


@bp.get("/api/v1/costs/openai-projection")
@administrator_required
def openai_projection():
    try:
        remaining = int(request.args["remaining"]) if "remaining" in request.args else None
        if remaining is not None and not 0 <= remaining <= 100_000_000:
            raise ValueError
        return openai_cost_projection(current_app.extensions["inktime_database"],
                                      model=request.args.get("model", "gpt-6-luna"), remaining=remaining)
    except (ValueError, TypeError):
        abort(400, description="remaining 必須是 0 至 100000000 的張數")


@bp.get("/costs")
@login_required
def costs_page():
    periods = usage_periods(
        str(current_app.extensions["inktime_settings_repository"].get("general.timezone", "Asia/Taipei"))
    )
    from inktime.app.services.budgets import BudgetService
    evidence = BudgetService._billable_evidence_sql()
    database = current_app.extensions["inktime_database"]
    with database.session() as connection:
        summary = connection.execute(
            f"""
            SELECT MIN(started_at) AS first_usage_at,COALESCE(SUM(CASE WHEN cost_source<>'unknown' AND started_at >= :day_start AND started_at < :day_end THEN COALESCE(actual_cost,estimated_cost) ELSE 0 END),0) today,
                   COALESCE(SUM(CASE WHEN cost_source<>'unknown' AND started_at >= :week_start AND started_at <= :now THEN COALESCE(actual_cost,estimated_cost) ELSE 0 END),0) week,
                   COALESCE(SUM(CASE WHEN cost_source<>'unknown' AND started_at >= :month_start AND started_at < :month_end THEN COALESCE(actual_cost,estimated_cost) ELSE 0 END),0) month,
                   COALESCE(SUM(CASE WHEN cost_source='unknown' AND {evidence} THEN 1 ELSE 0 END),0) unknown_count,
                   COALESCE(SUM(CASE WHEN cost_source='unknown' AND started_at >= :day_start AND started_at < :day_end AND {evidence} THEN 1 ELSE 0 END),0) today_unknown_count,
                   COALESCE(SUM(input_tokens),0) input_tokens,COALESCE(SUM(output_tokens),0) output_tokens
            FROM api_usage
            """,  # noqa: S608 -- fixed internal predicate; periods are bound.
            periods,
        ).fetchone()
        by_model = connection.execute(
            f"""SELECT provider,model,SUM(input_tokens) input_tokens,SUM(output_tokens) output_tokens,
                      SUM(CASE WHEN cost_source<>'unknown' THEN COALESCE(actual_cost,estimated_cost) ELSE 0 END) cost,
                      SUM(CASE WHEN cost_source='unknown' AND {evidence} THEN 1 ELSE 0 END) unknown_count,
                      COUNT(*) requests
               FROM api_usage GROUP BY provider,model ORDER BY cost DESC"""  # noqa: S608 -- fixed internal evidence predicate.
        ).fetchall()
        usage_retention = connection.execute(
            "SELECT retention_days FROM data_retention_policies WHERE data_type='api_usage'"
        ).fetchone()
    reserve = float(
        current_app.extensions["inktime_settings_repository"].get("budget.unknown_request_reserve", 0.25)
    )
    summary = dict(summary)
    summary["unknown_reserve"] = reserve
    summary["reserved_today"] = int(summary["today_unknown_count"]) * reserve
    summary["cost_complete"] = int(summary["unknown_count"]) == 0
    summary["usage_retention_days"] = (
        int(usage_retention["retention_days"]) if usage_retention is not None else None
    )
    return render_template("costs.html", summary=summary, by_model=by_model,
                           openai_projection=openai_cost_projection(database))
