from __future__ import annotations

from flask import Blueprint, current_app, render_template

from inktime.app.web.ai_readiness import MODE_LABELS, ai_readiness_snapshot
from inktime.app.services.usage_periods import usage_periods
from inktime.app.web.access import login_required
from inktime.app.repositories.analysis_history import historical_model_sql


bp = Blueprint("dashboard", __name__)


def _configured_step(
    number: int,
    title: str,
    *,
    complete: bool,
    current: str,
    detail: str,
    action_label: str,
    action_url: str,
    attention: bool = False,
    required: bool = True,
    group: str | None = None,
) -> dict:
    return {
        "number": number,
        "title": title,
        "complete": complete,
        "attention": bool(complete and attention),
        "current": current,
        "detail": detail,
        "action_label": action_label,
        "action_url": action_url,
        "required": required,
        "group": group or ("required" if required else "recommended"),
    }


def _setup_overview(connection) -> dict:
    settings = current_app.extensions["inktime_settings_repository"]
    providers = current_app.extensions["inktime_provider_repository"]
    provider_service = current_app.extensions["inktime_provider_service"]
    readiness = ai_readiness_snapshot(settings, providers, provider_service)
    routes = provider_service.usable_route_snapshot()

    libraries = connection.execute(
        """SELECT l.name,s.status,s.failed_count,
                  (SELECT COUNT(*) FROM photos p WHERE p.library_id=l.id AND p.lifecycle_status='active') AS photos
           FROM libraries l LEFT JOIN scan_runs s ON s.id=(
               SELECT recent.id FROM scan_runs recent WHERE recent.library_id=l.id
               ORDER BY recent.started_at DESC,recent.id DESC LIMIT 1
           ) WHERE l.enabled=1 ORDER BY l.name,l.id"""
    ).fetchall()
    library_count = len(libraries)
    photo_count = sum(r["photos"] for r in libraries)
    outstanding = [f"{r['name']}（{r['status'] or '待掃描'}，失敗 {r['failed_count'] or 0}，有效 {r['photos']}）"
                   for r in libraries if r["status"] != "completed" or r["failed_count"] or not r["photos"]]
    scan_ready = bool(libraries) and not outstanding

    mode = str(readiness["execution_mode"])
    uses_ai = mode in {"automatic_ai", "local_with_manual_ai", "seasonal_ai"}
    ai_mode = str(settings.get("analysis.ai_mode", "off"))
    strategy = str(settings.get("analysis.strategy", "single"))
    ai_mode_label = {
        "off": "關閉",
        "top_candidates": "只分析最佳候選",
        "full_library": "完整照片庫",
    }.get(ai_mode, ai_mode)
    strategy_label = {
        "local": "僅本機",
        "single": "單次完整分析",
        "smart_two_stage": "智慧兩階段",
    }.get(strategy, strategy)

    route_labels = [
        f"{str(route.get('display_name') or route['provider_id'])} / {str(route.get('model') or readiness['model'])}"
        for route in routes
    ]
    daily_limit = int(settings.get("analysis.ai_daily_photo_limit", 0) or 0)
    monthly_limit = int(settings.get("analysis.ai_monthly_photo_limit", 0) or 0)
    daily_stop = float(settings.get("budget.daily_stop", 0) or 0)
    monthly_stop = float(settings.get("budget.monthly_stop", 0) or 0)

    devices = [dict(row) for row in current_app.extensions["inktime_device_repository"].list()]
    paired_devices = [
        row for row in devices if bool(row.get("enabled")) and str(row.get("pairing_state")) == "paired"
    ]
    pending_devices = [row for row in devices if str(row.get("pairing_state")) == "pairing_pending"]
    seen_devices = [row for row in paired_devices if row.get("last_seen_at")]
    device_profiles = sorted({str(row.get("panel_profile") or "未指定") for row in paired_devices})

    schedules = current_app.extensions["inktime_schedule_repository"].list()
    enabled_schedules = [task for task in schedules if bool(task.get("enabled"))]
    schedule_warnings = [
        task
        for task in enabled_schedules
        if task.get("error_status") or (task.get("last_failure") and not task.get("last_success"))
    ]

    backup_enabled = bool(settings.get("backup.schedule_enabled", True))
    backup_retention = int(settings.get("backup.retention", 14) or 14)
    backups = list(current_app.extensions["inktime_backup_service"].list())
    latest_backup = backups[0].name if backups else "尚未建立"

    steps = (
        _configured_step(
            1,
            "照片來源與掃描",
            complete=scan_ready,
            attention=bool(outstanding),
            current=f"{library_count} 個照片庫、{photo_count} 張有效照片",
            detail=("待檢查 " + "、".join(outstanding) if outstanding else
                    "各啟用庫最近掃描均已完成" if libraries else "尚未啟用照片庫"),
            action_label="前往照片庫",
            action_url="/photos",
        ),
        _configured_step(
            2,
            "分析方式",
            complete=mode != "disabled" and bool(strategy),
            current=f"{MODE_LABELS.get(mode, mode)} · {ai_mode_label} · {strategy_label}",
            detail="先以僅本機模式驗證照片與版面；需要每張合格照片的完整描述時，使用自動 AI、完整照片庫與 single。切換模式不代表重送已有結果。",
            action_label="調整分析設定",
            action_url="/settings?search=分析執行模式",
        ),
        _configured_step(
            3,
            "Vision Provider 與模型",
            complete=bool(routes),
            current="、".join(route_labels) if route_labels else "尚無可用 Provider",
            detail=(
                f"目前有 {len(routes)} 條可用路由；新建立的 AI 工作會使用這裡顯示的 Provider／模型。"
                if routes
                else "必須啟用支援 Vision 的 Provider，填妥 Base URL、API Key 與模型。"
            ),
            action_label="設定模型服務",
            action_url="/providers",
            required=uses_ai,
        ),
        _configured_step(
            4,
            "用量限制與預算保護",
            complete=all(value > 0 for value in (daily_limit, monthly_limit, daily_stop, monthly_stop)),
            current=(
                f"每日 {str(daily_limit) + ' 張' if daily_limit else '不限制張數'}／每月 {str(monthly_limit) + ' 張' if monthly_limit else '不限制張數'} · "
                f"每日停用 US$ {daily_stop:g}／每月停用 US$ {monthly_stop:g}"
            ),
            detail="達到照片數或成本上限時會停止新增模型請求，避免失控使用。",
            action_label="調整限制與預算",
            action_url="/settings?search=預算",
            required=uses_ai,
        ),
        _configured_step(
            5,
            "電子紙裝置",
            complete=bool(paired_devices),
            attention=bool(pending_devices) or (bool(paired_devices) and not seen_devices),
            current=(
                f"已配對 {len(paired_devices)} 台、待配對 {len(pending_devices)} 台"
                + (f" · 面板：{'、'.join(device_profiles)}" if device_profiles else "")
            ),
            detail=(
                f"已有 {len(seen_devices)} 台回報上線。"
                if seen_devices
                else "裝置設定已存在，但目前沒有已配對裝置回報上線。"
            ),
            action_label="查看裝置與配對",
            action_url="/devices",
        ),
        _configured_step(
            6,
            "自動排程",
            complete=bool(enabled_schedules),
            attention=bool(schedule_warnings),
            current=f"{len(enabled_schedules)} 個排程已啟用",
            detail=(
                f"其中 {len(schedule_warnings)} 個排程需要檢查最近失敗狀態。"
                if schedule_warnings
                else "掃描、AI、渲染與維護會依排程自動執行。"
            ),
            action_label="查看排程",
            action_url="/schedules",
            required=False,
        ),
        _configured_step(
            7,
            "備份與保留",
            complete=backup_enabled and bool(backups),
            attention=backup_enabled and not backups,
            current=f"自動備份{'已啟用' if backup_enabled else '未啟用'} · 保留 {backup_retention} 份",
            detail=(f"最近備份：{latest_backup}。重裝沿用原本 /data 與 /photos 掛載。"
                    "另將完整 /data 做一致性異機備份，包含 session.key 與分析輸入輸出檔；"
                    "網頁下載的資料庫備份不包含原始照片或外部分析檔案。"),
            action_label="查看與建立備份",
            action_url="/backups",
            required=True,
        ),
        _configured_step(
            8,
            "送出前排除與人工複核",
            complete=all(bool(settings.get(key, True)) for key in (
                "analysis.prefilter_enabled", "analysis.prefilter_screenshots", "analysis.prefilter_low_quality"
            )),
            current="截圖與低品質預篩選；所有已排除照片在送出前再次阻擋",
            detail="自動判斷可能誤判或漏判，請先在照片庫複核；已排除或禁止上傳者即使強制分析也不會送出，必須明確恢復才可分析。",
            action_label="檢查預篩選",
            action_url="/settings?search=預篩選",
            required=uses_ai,
        ),
        _configured_step(
            9,
            "日期、文句與雙照片版面",
            complete=True,
            current=f"版型 {settings.get('render.layout', 'auto_photo')} · 拍攝日期{'顯示' if settings.get('render.show_capture_date', True) else '隱藏'}",
            detail="橫向雙直圖、直向雙橫圖各有一句話與較小日期；沒有日期就留空。裝置個別版型優先於全域設定，變更後先預覽並產生新發布。",
            action_label="預覽與調整版面",
            action_url="/rendering",
            required=False,
            group="preferences",
        ),
        _configured_step(
            10,
            "長期運作與效能",
            complete=True,
            current=f"分析並行 {settings.get('analysis.concurrency', 1)} · 佇列倍率 {settings.get('worker.queue_multiplier', 1)}",
            detail="十萬張先維持低並行、檢查磁碟空間與三個服務的健康狀態；不明付費結果先查核供應商，勿重建資料庫或反覆重試。",
            action_label="查看執行監控",
            action_url="/activity",
            required=False,
        ),
    )
    required_steps = [step for step in steps if step["required"]]
    completed = sum(1 for step in required_steps if step["complete"])
    missing = len(required_steps) - completed
    attention = sum(1 for step in steps if step["attention"])
    runtime = current_app.extensions["inktime_runtime_config"]
    return {
        "steps": steps,
        "groups": tuple(
            {"key": key, "title": title, "steps": tuple(step for step in steps if step["group"] == key)}
            for key, title in (
                ("required", "必須完成的設定"),
                ("recommended", "非必要但建議查看"),
                ("preferences", "依照需求調整"),
            )
        ),
        "completed": completed,
        "total": len(required_steps),
        "missing": missing,
        "attention": attention,
        "percent": round(completed / len(required_steps) * 100),
        "environment": str(runtime.environment),
        "photo_dir": str(runtime.photo_dir),
        "data_dir": str(runtime.data_dir),
        "timezone": str(settings.get("general.timezone", "Asia/Taipei")),
        "runtime_timezone": str(runtime.timezone),
    }


@bp.get("/dashboard")
@login_required
def dashboard():
    periods = usage_periods(
        str(current_app.extensions["inktime_settings_repository"].get("general.timezone", "Asia/Taipei"))
    )
    database = current_app.extensions["inktime_database"]
    with database.session() as connection:
        counts = {
            "photos": connection.execute("SELECT COUNT(*) FROM photos").fetchone()[0],
            "analyzed": connection.execute("SELECT COUNT(*) FROM photos WHERE status='analyzed'").fetchone()[
                0
            ],
            "failed": connection.execute("SELECT COUNT(*) FROM photos WHERE status='failed'").fetchone()[0],
            "duplicates": connection.execute(
                "SELECT COUNT(*) FROM photos WHERE duplicate_group_id IS NOT NULL"
            ).fetchone()[0],
            "running_jobs": connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE status IN ('preparing','running','pausing','retrying')"
            ).fetchone()[0],
            "today_tokens": connection.execute(
                "SELECT COALESCE(SUM(input_tokens+output_tokens),0) FROM api_usage WHERE julianday(started_at) >= julianday(:day_start) AND julianday(started_at) < julianday(:day_end)",
                periods,
            ).fetchone()[0],
            "month_cost": connection.execute(
                "SELECT COALESCE(SUM(CASE WHEN cost_source<>'unknown' THEN COALESCE(actual_cost, estimated_cost) ELSE 0 END),0) FROM api_usage WHERE julianday(started_at) >= julianday(:month_start) AND julianday(started_at) < julianday(:month_end)",
                periods,
            ).fetchone()[0],
            "month_unknown_count": connection.execute(
                """
                SELECT COUNT(*) FROM api_usage
                WHERE cost_source='unknown'
                  AND julianday(started_at) >= julianday(:month_start) AND julianday(started_at) < julianday(:month_end)
                  AND (
                      COALESCE(input_tokens,0)>0 OR COALESCE(output_tokens,0)>0
                      OR COALESCE(cached_tokens,0)>0 OR COALESCE(reasoning_tokens,0)>0
                      OR COALESCE(cache_write_tokens,0)>0 OR COALESCE(request_body_bytes,0)>0
                      OR COALESCE(image_bytes,0)>0 OR COALESCE(actual_cost,0)>0
                      OR COALESCE(estimated_cost,0)>0
                  )
                """,
                periods,
            ).fetchone()[0],
        }
        model_counts = connection.execute(
            f"""
            SELECT COALESCE(SUM(current_model),0) AS current_model,
                   COALESCE(SUM(historical_model AND NOT current_model),0) AS historical_model
            FROM (
                SELECT a.photo_id,
                       MAX(a.schema_version IN (4,5,6) AND a.score_kind='semantic') AS current_model,
                       MAX({historical_model_sql()}) AS historical_model
                FROM photo_analysis a GROUP BY a.photo_id
            )
            """,  # noqa: S608 -- fixed presentation predicate, no request interpolation.
        ).fetchone()
        counts["current_model_analyzed"] = int(model_counts["current_model"])
        counts["historical_model_analyzed"] = int(model_counts["historical_model"])
        counts["model_analyzed"] = counts["current_model_analyzed"] + counts["historical_model_analyzed"]
        recent_errors = connection.execute(
            "SELECT error_code, message, last_seen_at, occurrences FROM job_errors WHERE resolved_at IS NULL ORDER BY last_seen_at DESC LIMIT 5"
        ).fetchall()
        severities = connection.execute(
            "SELECT lower(severity) severity,COUNT(*) count FROM job_errors WHERE resolved_at IS NULL GROUP BY lower(severity)"
        ).fetchall()
        setup = _setup_overview(connection)
    reserve = float(
        current_app.extensions["inktime_settings_repository"].get("budget.unknown_request_reserve", 0.25)
    )
    counts["month_unknown_reserve"] = int(counts["month_unknown_count"]) * reserve
    counts["cost_complete"] = int(counts["month_unknown_count"]) == 0
    issues = {str(row["severity"]): int(row["count"]) for row in severities}
    status_levels = (
        ("critical", "第 5 級", "嚴重故障", "需要立即處理，核心服務、儲存或資料安全可能受影響。"),
        ("error", "第 4 級", "部分失敗", "已有功能失敗，但其他功能可能仍可使用。"),
        ("warning", "第 3 級", "有警告", "目前仍可使用，但有狀態需要盡快檢查。"),
        ("info", "第 2 級", "有提示", "沒有失敗；有一般事件或建議可查看。"),
    )
    status = next(
        (
            {
                "level": level,
                "rank": rank,
                "label": label,
                "description": description,
                "count": int(issues.get(level, 0)),
            }
            for level, rank, label, description in status_levels
            if issues.get(level)
        ),
        {
            "level": "ok",
            "rank": "第 1 級",
            "label": "正常",
            "description": "目前沒有未解決的警告、錯誤或嚴重故障。",
            "count": 0,
        },
    )
    return render_template(
        "dashboard.html",
        counts=counts,
        recent_errors=recent_errors,
        issues=issues,
        system_status=status,
        setup=setup,
    )
