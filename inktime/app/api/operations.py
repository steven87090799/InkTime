from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from typing import Literal, TypedDict

from flask import Blueprint, abort, current_app, g, render_template, request, send_file, url_for

from inktime.app.core.json_values import (
    JsonScalarError,
    json_bool,
    json_int,
    json_object_payload,
    reject_unknown_fields,
)
from inktime.app.core.idempotency import request_fingerprint, scoped_idempotency_key
from inktime.app.core.security import redact
from inktime.app.domain.analysis.plan import canonical_json, fingerprint
from inktime.app.repositories.photo_analysis_retention import PhotoAnalysisRetentionConflictError

from inktime.app.core.paths import UnsafePathError, safe_join
from inktime.app.web.access import administrator_required, login_required
from inktime.app.workers.scanner import SCAN_MODES
from inktime.app.services.photo_scan_overview import photo_scan_overview


bp = Blueprint("operations", __name__)
PHOTO_ANALYSIS_RETENTION_CONFIRMATION = "DELETE_UNREFERENCED_PHOTO_ANALYSIS"
# Per-mode walk budgets for API-triggered scans, mirroring the equivalent
# scheduled tasks in repositories/schedules.py so the two entry points cannot
# diverge.  Without an explicit value the worker falls back to 900 seconds.
SCAN_TIMEOUT_SECONDS = {
    "incremental": 14400,
    "full": 28800,
    "metadata-only": 14400,
    "local-features-only": 14400,
    "manual": 14400,
}


class ActivityFilter(TypedDict):
    severity: str
    component: str
    job_id: str
    photo_id: str
    device_id: str
    query: str


class ActivitySourceDefinition(TypedDict):
    severity: str
    component: str | None
    job_id: str | None
    photo_id: str | None
    device_id: str | None
    query: str


def _payload(error_prefix: str = "OPS-001") -> dict:
    return json_object_payload(request, maximum_bytes=64 * 1024, error_prefix=error_prefix)


def _cache_cleanup_parameters(payload: dict) -> tuple[int, int]:
    return (
        json_int(
            payload,
            "max_bytes",
            default=5 * 1024 * 1024 * 1024,
            minimum=1,
            maximum=10 * 1024 * 1024 * 1024 * 1024,
            error_prefix="CACHE-001",
        ),
        json_int(
            payload,
            "retention_days",
            default=30,
            minimum=0,
            maximum=3650,
            error_prefix="CACHE-001",
        ),
    )


def _current_analysis_retention_identity() -> tuple[tuple[str, ...], tuple[str, ...]]:
    settings = current_app.extensions["inktime_settings_repository"]
    settings.invalidate_runtime_cache()
    strategy = str(settings.get("analysis.strategy", "single"))
    plan = current_app.extensions["inktime_analysis_service"].build_plan(
        strategy=strategy,
        provider_route=[] if strategy == "local" else current_app.extensions["inktime_provider_service"].usable_route_snapshot(),
        scoring_profile_id=str(current_app.extensions["inktime_scoring_repository"].current()["id"]),
    )
    identity_plan = dict(plan)
    identity_plan.pop("caption_display_controls", None)
    identity_plan.pop("repair_policy", None)
    return (
        tuple(sorted({fingerprint(plan), fingerprint(identity_plan)})),
        (canonical_json(plan),),
    )


def _activity_filters() -> ActivityFilter:
    return {
        "severity": request.args.get("severity", "").upper(),
        "component": request.args.get("component", "")[:80],
        "job_id": request.args.get("job_id", "")[:64],
        "photo_id": request.args.get("photo_id", "")[:64],
        "device_id": request.args.get("device_id", "")[:128],
        "query": request.args.get("query", "").strip()[:160],
    }


def _activity_source_filters(
    filters: ActivityFilter,
    source: Literal["activity", "job", "device", "error"],
) -> tuple[str, list[str]]:
    """Build fixed-column filters before ordering, cursoring and LIMIT."""

    source_definitions: dict[str, ActivitySourceDefinition] = {
        "activity": {
            "severity": "upper(severity)",
            "component": "component",
            "job_id": "job_id",
            "photo_id": "photo_id",
            "device_id": "device_id",
            "query": "message || ' ' || event || ' ' || COALESCE(error_code,'')",
        },
        "job": {
            "severity": "'INFO'",
            "component": "'job'",
            "job_id": "job_id",
            "photo_id": None,
            "device_id": None,
            "query": "message || ' ' || event",
        },
        "device": {
            "severity": "upper(level)",
            "component": "'device'",
            "job_id": None,
            "photo_id": None,
            "device_id": "device_id",
            "query": "message || ' ' || event || ' ' || COALESCE(error_code,'')",
        },
        "error": {
            "severity": "upper(severity)",
            "component": "component",
            "job_id": "job_id",
            "photo_id": "photo_id",
            "device_id": None,
            "query": "message || ' ' || COALESCE(error_code,'')",
        },
    }
    definitions = source_definitions[source]
    clauses: list[str] = []
    parameters: list[str] = []
    severity = filters["severity"]
    if severity in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        clauses.append(f"{definitions['severity']}=?")
        parameters.append(severity)
    for key in ("component", "job_id", "photo_id", "device_id"):
        if not filters[key]:
            continue
        column = definitions[key]
        if column is None:
            clauses.append("1=0")
        else:
            clauses.append(f"{column}=?")
            parameters.append(filters[key])
    if filters["query"]:
        escaped = (
            filters["query"].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        )
        clauses.append(f"lower({definitions['query']}) LIKE ? ESCAPE '\\'")
        parameters.append(f"%{escaped.casefold()}%")
    return (" AND " + " AND ".join(clauses) if clauses else ""), parameters


def _activity_cursor(raw: str | int | None) -> dict[str, int]:
    """Decode a per-source cursor; numeric cursors remain backward compatible."""
    value = str(raw or "").strip()
    if not value:
        return {"activity": 0, "job": 0, "device": 0, "error": 0}
    if len(value) > 79:
        raise ValueError("ACTIVITY-001 cursor 格式錯誤")

    def component(part: str) -> int:
        if not part.isascii() or not part.isdecimal() or len(part) > 19:
            raise ValueError("ACTIVITY-001 cursor 格式錯誤")
        number = int(part)
        if number > 2**63 - 1:
            raise ValueError("ACTIVITY-001 cursor 超過整數上限")
        return number

    parts = value.split(":")
    if len(parts) == 4:
        return dict(zip(("activity", "job", "device", "error"), (component(part) for part in parts), strict=True))
    if len(parts) == 1:
        # The former UI only advanced activity_events. Replaying the other
        # bounded sources from zero avoids silently losing their first page.
        return {"activity": component(value), "job": 0, "device": 0, "error": 0}
    raise ValueError("ACTIVITY-001 cursor 格式錯誤")


def _encode_activity_cursor(cursor: dict[str, int]) -> str:
    return ":".join(str(max(0, int(cursor[key]))) for key in ("activity", "job", "device", "error"))


def _activity_source_order(cursor: int) -> str:
    """Start at the newest bounded page, then drain newer rows oldest-first."""

    return "DESC" if int(cursor) == 0 else "ASC"


def _timeline_rows(
    connection, filters: ActivityFilter, after: dict[str, int], *, exporting: bool = False
) -> tuple[list[dict], str]:
    """Read every source with a bounded per-source incremental cursor."""
    source_limit = 50
    order = (lambda _: 'ASC') if exporting else _activity_source_order
    cursor = {key: max(0, int(value)) for key, value in after.items()}
    rows: list[dict] = []
    activity_where, activity_parameters = _activity_source_filters(filters, "activity")
    for row in connection.execute(
        f"SELECT id,source,source_id,severity,component,event,message,job_id,photo_id,device_id,stage,progress_done,progress_total,error_code,trace_id,details_json,created_at FROM activity_events WHERE id>?{activity_where} ORDER BY id {order(cursor['activity'])} LIMIT ?",  # noqa: S608
        (cursor["activity"], *activity_parameters, source_limit),
    ).fetchall():
        cursor["activity"] = max(cursor["activity"], int(row["id"]))
        item = dict(row)
        item.update(
            {
                "source": item.get("source") or "activity_events",
                "source_id": str(item.get("source_id") or item["id"]),
                "occurred_at": item["created_at"],
            }
        )
        rows.append(item)
    job_where, job_parameters = _activity_source_filters(filters, "job")
    for row in connection.execute(
        f"SELECT id,job_id,event,message,details_json,created_at FROM job_events WHERE id>?{job_where} ORDER BY id {order(cursor['job'])} LIMIT ?",  # noqa: S608
        (cursor["job"], *job_parameters, source_limit),
    ).fetchall():
        cursor["job"] = max(cursor["job"], int(row["id"]))
        rows.append(
            {
                "id": f"job:{row['id']}",
                "source": "job_events",
                "source_id": str(row["id"]),
                "severity": "INFO",
                "component": "job",
                "event": row["event"],
                "message": row["message"],
                "job_id": row["job_id"],
                "photo_id": None,
                "device_id": None,
                "stage": None,
                "progress_done": None,
                "progress_total": None,
                "error_code": None,
                "trace_id": None,
                "details_json": row["details_json"],
                "created_at": row["created_at"],
                "occurred_at": row["created_at"],
            }
        )
    device_where, device_parameters = _activity_source_filters(filters, "device")
    for row in connection.execute(
        f"SELECT id,device_id,level,event,error_code,message,details_json,created_at FROM device_events WHERE id>?{device_where} ORDER BY id {order(cursor['device'])} LIMIT ?",  # noqa: S608
        (cursor["device"], *device_parameters, source_limit),
    ).fetchall():
        cursor["device"] = max(cursor["device"], int(row["id"]))
        level = str(row["level"]).upper()
        rows.append(
            {
                "id": f"device:{row['id']}",
                "source": "device_events",
                "source_id": str(row["id"]),
                "severity": {"INFO": "INFO", "WARNING": "WARNING", "ERROR": "ERROR", "CRITICAL": "CRITICAL"}.get(level, "INFO"),
                "component": "device",
                "event": row["event"],
                "message": row["message"],
                "job_id": None,
                "photo_id": None,
                "device_id": row["device_id"],
                "stage": None,
                "progress_done": None,
                "progress_total": None,
                "error_code": row["error_code"],
                "trace_id": None,
                "details_json": row["details_json"],
                "created_at": row["created_at"],
                "occurred_at": row["created_at"],
            }
        )
    error_where, error_parameters = _activity_source_filters(filters, "error")
    for row in connection.execute(
        f"SELECT id,job_id,photo_id,component,error_code,severity,message,occurrences,first_seen_at,last_seen_at,resolved_at,resolution_note,activity_seq FROM job_errors WHERE activity_seq>?{error_where} ORDER BY activity_seq {order(cursor['error'])} LIMIT ?",  # noqa: S608
        (cursor["error"], *error_parameters, source_limit),
    ).fetchall():
        cursor["error"] = max(cursor["error"], int(row["activity_seq"]))
        rows.append(
            {
                "id": f"error:{row['id']}",
                "source": "job_errors",
                "source_id": str(row["id"]),
                "severity": str(row["severity"]).upper(),
                "component": row["component"],
                "event": "error_resolved" if row["resolved_at"] else "error",
                "message": row["message"],
                "job_id": row["job_id"],
                "photo_id": row["photo_id"],
                "device_id": None,
                "stage": None,
                "progress_done": None,
                "progress_total": None,
                "error_code": row["error_code"],
                "trace_id": None,
                "details_json": {"occurrences": row["occurrences"], "first_seen_at": row["first_seen_at"], "resolved_at": row["resolved_at"], "resolution_note": row["resolution_note"]},
                "created_at": row["resolved_at"] or row["last_seen_at"],
                "occurred_at": row["resolved_at"] or row["last_seen_at"],
            }
        )
    unique = {(item["source"], item["source_id"]): item for item in rows}
    ordered = sorted(
        unique.values(),
        key=lambda item: (str(item["occurred_at"]), str(item["source"]), str(item["source_id"])),
        reverse=True,
    )
    return [redact(item) for item in ordered][:200], _encode_activity_cursor(cursor)


@bp.get("/activity")
@login_required
def activity_page():
    return render_template("activity.html", settings=current_app.extensions["inktime_settings_repository"])


@bp.get("/api/v1/activity")
@login_required
def activity_feed():
    try:
        after = _activity_cursor(request.args.get("after"))
    except ValueError:
        abort(400, description="ACTIVITY-001 cursor 格式錯誤")
    filters = _activity_filters()
    with current_app.extensions["inktime_database"].session() as connection:
        events, next_cursor = _timeline_rows(connection, filters, after)
        summary = connection.execute(
            "SELECT COUNT(*) running_jobs FROM jobs WHERE status IN ('running','retrying','pausing')"
        ).fetchone()
        queue = {r[0]: int(r[1]) for r in connection.execute(
            """SELECT CASE WHEN j.status NOT IN ('running','retrying') THEN 'blocked'
                           WHEN i.status='running' THEN 'running'
                           WHEN julianday(i.available_at)>julianday('now') THEN 'deferred'
                           ELSE 'waiting' END bucket,COUNT(*)
               FROM job_items i JOIN jobs j ON j.id=i.job_id
               WHERE i.status IN ('pending','retrying','running') GROUP BY bucket"""
        )}
        issues = connection.execute(
            "SELECT upper(severity) severity,COUNT(*) count FROM job_errors WHERE resolved_at IS NULL GROUP BY upper(severity)"
        ).fetchall()
    levels = {row["severity"]: int(row["count"]) for row in issues}
    status = (
        "嚴重故障"
        if levels.get("CRITICAL")
        else "部分失敗"
        if levels.get("ERROR")
        else "有警告"
        if levels.get("WARNING")
        else "正常"
    )
    return {
        "events": events,
        "next_cursor": next_cursor,
        "summary": {
            "status": status,
            "running_jobs": int(summary["running_jobs"]),
            "queue": queue.get("waiting", 0),
            "queue_breakdown": queue,
            "issues": levels,
        },
    }


@bp.get("/api/v1/activity/download")
@administrator_required
def activity_download():
    import json

    import tempfile

    filters = _activity_filters()
    cursor = _activity_cursor(None)
    output = tempfile.SpooledTemporaryFile(max_size=1024 * 1024)
    try:
        output.write(b"[")
        separator = b""
        with current_app.extensions["inktime_database"].session() as connection:
            connection.execute("BEGIN")
            while True:
                rows, next_cursor = _timeline_rows(connection, filters, cursor, exporting=True)
                if not rows:
                    break
                for row in rows:
                    output.write(separator + json.dumps(row, ensure_ascii=False).encode())
                    separator = b","
                cursor = _activity_cursor(next_cursor)
        output.write(b"]")
        output.seek(0)
        return send_file(output, mimetype="application/json", as_attachment=True,
                         download_name="inktime-activity.json", etag=False, conditional=False)
    except BaseException:
        output.close()
        raise


@bp.get("/diagnostics")
@login_required
def diagnostics_page():
    return render_template(
        "diagnostics.html", diagnostics=current_app.extensions["inktime_diagnostics_service"].snapshot(force_backups=request.args.get("refresh") == "backups")
    )


@bp.get("/api/v1/diagnostics/bundle")
@administrator_required
def diagnostic_bundle():
    return send_file(
        current_app.extensions["inktime_diagnostics_service"].bundle(),
        mimetype="application/zip",
        as_attachment=True,
        download_name="inktime-diagnostics.zip",
    )


@bp.get("/errors")
@login_required
def errors_page():
    page = request.args.get("page", 1, type=int)
    if page is None or page < 1 or page > 10_000_000:
        abort(400, description="頁碼不合法")
    with current_app.extensions["inktime_database"].session() as connection:
        total = connection.execute("SELECT COUNT(*) FROM job_errors").fetchone()[0]
        errors = connection.execute(
            "SELECT * FROM job_errors ORDER BY resolved_at IS NULL DESC,last_seen_at DESC,id DESC LIMIT 100 OFFSET ?",
            ((page - 1) * 100,),
        ).fetchall()
    return render_template("errors.html", errors=errors, page=page, total=total)


@bp.post("/api/v1/errors/<int:error_id>/resolve")
@administrator_required
def resolve_error(error_id: int):
    from datetime import datetime, timezone

    payload = _payload()
    with current_app.extensions["inktime_database"].session() as connection:
        cursor = connection.execute(
            "UPDATE job_errors SET resolved_at=?,resolution_note=? WHERE id=? AND resolved_at IS NULL",
            (datetime.now(timezone.utc).isoformat(), str(payload.get("note", ""))[:1000], error_id),
        )
        if cursor.rowcount != 1:
            if connection.execute("SELECT 1 FROM job_errors WHERE id=?", (error_id,)).fetchone():
                abort(409, description="錯誤已結案，請重新整理檢視備註")
            abort(404)
    return {"status": "ok"}


@bp.get("/backups")
@login_required
def backups_page():
    backups = []
    for path in current_app.extensions["inktime_backup_service"].list():
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        backups.append(
            {
                "name": path.name,
                "size": stat.st_size,
                "modified_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
            }
        )
    settings = current_app.extensions["inktime_settings_repository"]
    return render_template(
        "backups.html",
        backups=backups,
        restore_failure=current_app.extensions["inktime_backup_service"].last_restore_failure(),
        backup_schedule_enabled=bool(settings.get("backup.schedule_enabled", True)),
        backup_hour=int(settings.get("backup.hour", 3)),
        backup_retention=int(settings.get("backup.retention", 14)),
    )


@bp.post("/api/v1/backups")
@administrator_required
def create_backup():
    jobs = current_app.extensions["inktime_job_repository"]
    with jobs.database.operation_lock("manual-backup-enqueue"):
        reused = jobs.active_dedupe_job("manual-backup") is not None
        job_id = jobs.create_maintenance(kind="backup", name="手動備份", settings={"source": "manual-backup", "max_attempts": 1},
                                         created_by=str(g.user["id"]), dedupe_key="manual-backup")
        jobs.transition(job_id, {"pending"}, "running", "manual_backup_started")
    return {"job_id": job_id, "detail_url": f"/jobs/{job_id}", "reused": reused}, 202


@bp.get("/api/v1/backups/<name>")
@administrator_required
def download_backup(name: str):
    root = current_app.extensions["inktime_backup_service"].backup_dir
    try:
        path = safe_join(root, name)
    except UnsafePathError:
        abort(404)
    if not path.is_file() or not path.name.startswith("inktime-backup-") or path.suffix != ".zip":
        abort(404)
    return send_file(path, mimetype="application/zip", as_attachment=True, download_name=path.name)


@bp.get("/maintenance")
@login_required
def maintenance_page():
    return render_template(
        "maintenance.html",
        photo_dir=current_app.config["INKTIME_PHOTO_DIR"],
        scan=photo_scan_overview(
            photos=current_app.extensions["inktime_photo_repository"],
            jobs=current_app.extensions["inktime_job_repository"],
            schedules=current_app.extensions["inktime_schedule_repository"],
            photo_dir=current_app.config["INKTIME_PHOTO_DIR"],
            timezone=str(current_app.extensions["inktime_settings_repository"].get("general.timezone")),
        ),
    )


@bp.get("/schedules")
@login_required
def schedules_page():
    tasks = current_app.extensions["inktime_schedule_repository"].list()
    labels = {
        "incremental_scan": "新安裝預設每月執行一次；沿用既有 Scanner 的增量入口，不重新走訪已完成的分析。既有自訂 cron 會保留。",
        "full_reconcile": "新安裝預設低頻年度 reconcile；完整掃描仍受 Missing 安全比例與人工確認機制保護。既有自訂 cron 會保留。",
        "display_prepare": "僅建立背景換圖／渲染工作；ESP32 下載不會等待掃描、AI 或渲染。",
        "ai_schedule": "只安排既有 AI 工作入口，不改變分析內容與 Schema。",
        "cache_cleanup": "只處理縮圖快取，不會刪除原始照片、正式 Release 或目前使用的 Release。",
    }
    devices = current_app.extensions["inktime_device_repository"].list() if g.user["role"] == "administrator" else []
    return render_template(
        "schedules.html", tasks=tasks, labels=labels,
        device_names={str(device["id"]): str(device["name"]) for device in devices},
    )


@bp.get("/api/v1/schedules")
@administrator_required
def list_schedules():
    return {"tasks": current_app.extensions["inktime_schedule_repository"].list()}


@bp.post("/api/v1/schedules/<key>/preview")
@administrator_required
def preview_schedule(key: str):
    task = current_app.extensions["inktime_schedule_repository"].get(key)
    if task is None:
        abort(404)
    if str(task["kind"]) != "render":
        abort(400, description="SCHEDULE-003 只有換圖排程支援實際 Playlist 預覽")
    payload = _payload("SCHEDULE-003")
    target_date = None
    if payload.get("target_date") is not None:
        try:
            target_date = date.fromisoformat(str(payload["target_date"]))
        except ValueError:
            abort(400, description="SCHEDULE-003 target_date 必須是 YYYY-MM-DD")
    device_id = payload.get("device_id")
    if device_id is not None and not isinstance(device_id, str):
        abort(400, description="SCHEDULE-003 device_id 必須是字串")
    try:
        return current_app.extensions["inktime_display_preparation_service"].preview(
            task["config"], target_date=target_date, device_id=device_id
        )
    except ValueError as exc:
        abort(409, description=f"SCHEDULE-003 {exc}")


@bp.patch("/api/v1/schedules/<key>")
@administrator_required
def update_schedule(key: str):
    payload = _payload("SCHEDULE-002")
    try:
        task = current_app.extensions["inktime_schedule_repository"].update(
            key, payload, str(current_app.extensions["inktime_settings_repository"].get("general.timezone"))
        )
    except KeyError:
        abort(404)
    except ValueError as exc:
        abort(400, description=f"SCHEDULE-002 {exc}")
    return {"task": task}


@bp.post("/api/v1/schedules/<key>/run")
@administrator_required
def run_schedule_now(key: str):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    task = current_app.extensions["inktime_schedule_repository"].get(key)
    if task is None:
        abort(404)
    from inktime.app.workers.scheduler import SchedulerRunner

    now = datetime.now(
        ZoneInfo(str(current_app.extensions["inktime_settings_repository"].get("general.timezone")))
    )
    try:
        request_key = scoped_idempotency_key(
            f"manual-{key}", str(g.user["id"]), request.headers.get("Idempotency-Key")
        )
        result = SchedulerRunner(current_app)._enqueue_task(
            task, now, force=True, trigger_source="manual", request_key=request_key
        )
    except Exception as exc:
        abort(409, description=f"SCHEDULE-003 {exc}")
    if result and result.get("job_id"):
        return dict(result, detail_url=f"/jobs/{result['job_id']}"), 202
    return result or {"status": "no_work"}, 200


def _active_thumbnail_hashes() -> set[str]:
    with current_app.extensions["inktime_database"].session() as connection:
        return {
            str(row[0]).casefold()
            for row in connection.execute(
                "SELECT DISTINCT sha256 FROM photos WHERE sha256 IS NOT NULL "
                "AND lifecycle_status NOT IN ('deleted','archived')"
            )
        }


@bp.post("/api/v1/maintenance/cache/estimate")
@administrator_required
def estimate_cache_cleanup():
    payload = _payload("CACHE-001")
    cache = current_app.extensions["inktime_thumbnail_cache"]
    try:
        max_bytes, retention_days = _cache_cleanup_parameters(payload)
    except JsonScalarError as exc:
        abort(400, description=str(exc))
    return cache.estimate_cleanup(
        max_bytes=max_bytes, retention_days=retention_days, active_hashes=_active_thumbnail_hashes()
    )


@bp.post("/api/v1/maintenance/cache/cleanup")
@administrator_required
def cleanup_cache():
    payload = _payload("CACHE-001")
    cache = current_app.extensions["inktime_thumbnail_cache"]
    try:
        max_bytes, retention_days = _cache_cleanup_parameters(payload)
    except JsonScalarError as exc:
        abort(400, description=str(exc))
    return cache.cleanup(
        retained_lookup=current_app.extensions["inktime_photo_repository"].active_hashes_for,
        max_bytes=max_bytes, retention_days=retention_days, active_hashes=_active_thumbnail_hashes()
    )


@bp.post("/api/v1/maintenance/photo-analysis-retention")
@administrator_required
def maintain_photo_analysis_retention():
    payload = _payload("RETENTION-001")
    try:
        reject_unknown_fields(
            payload,
            {"dry_run", "batch_size", "confirmation", "expected_inventory_digest"},
            error_prefix="RETENTION-001",
        )
        dry_run = json_bool(payload, "dry_run", default=True, error_prefix="RETENTION-001")
        batch_size = json_int(
            payload,
            "batch_size",
            default=200,
            minimum=1,
            maximum=500,
            error_prefix="RETENTION-001",
        )
    except JsonScalarError as exc:
        abort(400, description=str(exc))
    current_fingerprints, current_specs = _current_analysis_retention_identity()
    repository = current_app.extensions["inktime_photo_analysis_retention_repository"]
    if dry_run:
        inventory = repository.inventory(
            current_fingerprints=current_fingerprints,
            current_specs=current_specs,
        )
        if _current_analysis_retention_identity() != (current_fingerprints, current_specs):
            abort(409, description="RETENTION-002 設定已變更，請重新預覽")
        inventory["current_fingerprints"] = list(current_fingerprints)
        return inventory
    if str(payload.get("confirmation") or "") != PHOTO_ANALYSIS_RETENTION_CONFIRMATION:
        abort(
            409,
            description=(
                "RETENTION-002 apply requires confirmation="
                f"{PHOTO_ANALYSIS_RETENTION_CONFIRMATION}"
            ),
        )
    try:
        result = repository.prune_batch(
            current_fingerprints=current_fingerprints,
            current_specs=current_specs,
            batch_size=batch_size,
            expected_inventory_digest=str(payload.get("expected_inventory_digest") or ""),
        )
    except PhotoAnalysisRetentionConflictError as exc:
        abort(409, description=str(exc))
    result["current_fingerprints"] = list(current_fingerprints)
    return result


@bp.post("/api/v1/maintenance/scan")
@administrator_required
def enqueue_scan():
    payload = _payload("SCAN-003")
    root_path = str(payload.get("root_path", "")).strip()
    if not root_path:
        abort(400, description="SCAN-001 請輸入照片資料夾路徑")
    root = Path(root_path).resolve()
    photo_root = Path(current_app.config["INKTIME_PHOTO_DIR"]).resolve()
    if not root.is_relative_to(photo_root):
        abort(400, description="SCAN-003 掃描路徑必須位於已設定的照片掛載目錄內")
    root_path = str(root)
    mode = str(payload.get("mode", "incremental"))
    if mode not in SCAN_MODES:
        abort(400, description="SCAN-003 不支援的掃描模式")
    try:
        build_thumbnails = json_bool(
            payload,
            "build_thumbnails",
            default=mode != "metadata-only",
            error_prefix="SCAN-003",
        )
    except JsonScalarError as exc:
        abort(400, description=str(exc))
    repository = current_app.extensions["inktime_job_repository"]
    settings = {
        "root_path": root_path,
        "library_name": str(payload.get("library_name", "主要照片庫")),
        "build_thumbnails": build_thumbnails,
        "mode": mode,
        "trigger_source": "api",
        # An API scan must get the same walk budget as the equivalent scheduled
        # task (schedules.py: incremental 14400s, full_reconcile 28800s).  The
        # process boundary otherwise falls back to 900s (workers/runner.py), and
        # JOB-LOCAL-TIMEOUT is TERMINAL_NO_RETRY, so a large first-time library
        # scan is hard-killed mid-walk and dead-lettered with no retry.
        "timeout_seconds": SCAN_TIMEOUT_SECONDS[mode],
    }
    scan_name = str(payload.get("name", "增量照片資料庫掃描"))
    idempotency_key = scoped_idempotency_key("scan", str(g.user["id"]), request.headers.get("Idempotency-Key"))
    try:
        job_id = repository.create_maintenance(
            kind="scan",
            name=scan_name,
            settings=settings,
            created_by=g.user["id"],
            dedupe_key=idempotency_key,
            request_fingerprint=(
                request_fingerprint({"name": scan_name, "settings": settings})
                if idempotency_key
                else None
            ),
        )
    except ValueError as exc:
        abort(409, description=str(exc))
    current_app.extensions["inktime_job_service"].start_if_pending(job_id)
    return {"id": job_id, "detail_url": f"/jobs/{job_id}"}, 202


@bp.get("/api/v1/scans/<scan_id>")
@login_required
def scan_detail(scan_id: str):
    repository = current_app.extensions["inktime_photo_repository"]
    scan = repository.get_scan(scan_id)
    if scan is None:
        abort(404)
    try:
        limit = int(request.args.get("limit", "200"))
        after_id = int(request.args.get("after_id", "0"))
    except (TypeError, ValueError):
        abort(400, description="SCAN-001 錯誤清單分頁參數不合法")
    if not 1 <= limit <= 500 or after_id < 0:
        abort(400, description="SCAN-001 錯誤清單每頁 1–500 筆，游標不得為負數")
    with current_app.extensions["inktime_database"].session() as connection:
        errors = connection.execute(
            """
            SELECT id,scan_id,photo_id,stage,error_code,exception_type,retryable,masked_path,created_at
            FROM scan_errors WHERE scan_id=? AND id>? ORDER BY id LIMIT ?
            """,
            (scan_id, after_id, limit + 1),
        ).fetchall()
        total = connection.execute("SELECT COUNT(*) FROM scan_errors WHERE scan_id=?", (scan_id,)).fetchone()[0]
    has_more = len(errors) > limit
    page = errors[:limit]
    return {"scan": dict(scan), "errors": [dict(error) for error in page], "errors_total": total,
            "has_more": has_more, "next_after_id": int(page[-1]["id"]) if has_more else None}


@bp.post("/api/v1/scans/<scan_id>/confirm-missing")
@administrator_required
def confirm_scan_missing(scan_id: str):
    try:
        marked = current_app.extensions["inktime_photo_repository"].confirm_missing(scan_id)
    except KeyError:
        abort(404)
    except ValueError as exc:
        abort(409, description=str(exc))
    return {"scan_id": scan_id, "missing_marked": marked, "status": "confirmed"}


@bp.post("/api/v1/maintenance/virtual-display")
@administrator_required
def enqueue_virtual_display():
    """掃描固定投放資料夾，只建立本次瀏覽器測試畫面。"""
    settings = current_app.extensions["inktime_settings_repository"]
    repository = current_app.extensions["inktime_job_repository"]
    job_id = repository.create_maintenance(
        kind="virtual_display",
        name="虛擬墨水屏：掃描與預覽",
        settings={
            "root_path": str(current_app.config["INKTIME_PHOTO_DIR"]),
            "library_name": "電子紙模擬照片",
            "profile_key": str(settings.get("render.profile", "safe_4c")),
            "quantity": max(1, min(int(settings.get("render.quantity", 5)), 50)),
        },
        created_by=g.user["id"],
    )
    current_app.extensions["inktime_job_service"].start(job_id)
    return {
        "id": job_id,
        "detail_url": f"/jobs/{job_id}",
        "receiver_url": url_for("rendering.virtual_display_page", job_id=job_id),
    }, 202
