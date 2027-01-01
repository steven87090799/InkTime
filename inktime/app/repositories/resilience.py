"""決策、裝置韌性與發布安全的集中資料契約。

所有寫入透過 Database.transaction() 完成；此模組刻意只保存有界候選摘要，
避免把完整照片庫或敏感照片路徑帶進追蹤／管理 API。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from math import ceil
from hashlib import sha256
import json
import logging
from typing import Any, Iterable
from uuid import uuid4
from zoneinfo import ZoneInfo as DeviceZoneInfo

from inktime.app.core.json_values import json_bool, json_int, nullable_json_int
from inktime.app.core.logging import log_event, should_log_rate_limited
from inktime.app.db import Database
from inktime.app.domain.analysis.scoring import SEMANTIC_SCORE_KIND


LOGGER = logging.getLogger("resilience")


FEEDBACK_TYPES = {
    "LIKE",
    "DISLIKE",
    "SKIP_TEMPORARILY",
    "NEVER_SHOW",
    "RESTORE",
    "PAIR_LIKE",
    "PAIR_UNRELATED",
    "LAYOUT_LIKE",
    "LAYOUT_DISLIKE",
    "CAPTION_LIKE",
    "CAPTION_DISLIKE",
    "PREFER_PRODUCTION",
    "PREFER_SHADOW",
}
QUEUE_EVENTS = {
    "MANIFEST_RECEIVED",
    "DOWNLOAD_STARTED",
    "DOWNLOAD_COMPLETED",
    "HASH_VERIFIED",
    "DISPLAY_STARTED",
    "DISPLAY_COMPLETED",
    "DISPLAY_FAILED",
}
QUEUE_STATUS_FOR_EVENT = {
    "MANIFEST_RECEIVED": "AVAILABLE",
    "DOWNLOAD_STARTED": "AVAILABLE",
    "DOWNLOAD_COMPLETED": "DOWNLOADED",
    "HASH_VERIFIED": "ACKNOWLEDGED",
    "DISPLAY_STARTED": "ACKNOWLEDGED",
    "DISPLAY_COMPLETED": "DISPLAYED",
    "DISPLAY_FAILED": "FAILED",
}
QUEUE_ALLOWED_EVENTS = {
    "READY": {"MANIFEST_RECEIVED", "DOWNLOAD_STARTED", "DISPLAY_FAILED"},
    "AVAILABLE": {"MANIFEST_RECEIVED", "DOWNLOAD_STARTED", "DOWNLOAD_COMPLETED", "DISPLAY_FAILED"},
    "DOWNLOADED": {"DOWNLOAD_COMPLETED", "HASH_VERIFIED", "DISPLAY_FAILED"},
    "ACKNOWLEDGED": {"HASH_VERIFIED", "DISPLAY_STARTED", "DISPLAY_COMPLETED", "DISPLAY_FAILED"},
    "DISPLAYED": {"DISPLAY_COMPLETED"},
    "FAILED": set(),
    "EXPIRED": set(),
    "CANCELLED": set(),
    "PENDING": set(),
}
ROLL_OUT_STATES = {
    "DRAFT": {"VALIDATING", "CANCELLED"},
    "VALIDATING": {"CANARY", "FAILED", "CANCELLED"},
    "CANARY": {"OBSERVING", "PAUSED", "ROLLING_BACK", "FAILED", "CANCELLED"},
    "OBSERVING": {"EXPANDING", "PAUSED", "ROLLING_BACK", "COMPLETED", "FAILED"},
    "EXPANDING": {"OBSERVING", "PAUSED", "ROLLING_BACK", "COMPLETED", "FAILED"},
    "PAUSED": {"CANARY", "OBSERVING", "EXPANDING", "ROLLING_BACK", "CANCELLED"},
    "ROLLING_BACK": {"ROLLED_BACK", "FAILED"},
    "COMPLETED": set(),
    "ROLLED_BACK": set(),
    "FAILED": set(),
    "CANCELLED": set(),
}
CLEANUP_AUDIT_RETENTION_DAYS = 90
CLEANUP_AUDIT_BATCH_SIZE = 10


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: Any, *, sort_keys: bool = False) -> str:
    return json.dumps(
        value if value is not None else {}, ensure_ascii=False, separators=(",", ":"), sort_keys=sort_keys
    )


class ResilienceRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    @staticmethod
    def pagination(page: Any, page_size: Any, *, maximum: int = 100) -> tuple[int, int]:
        try:
            number, size = int(page or 1), int(page_size or 30)
        except (TypeError, ValueError) as exc:
            raise ValueError("DECISION-001 分頁格式錯誤") from exc
        if number < 1 or not 1 <= size <= maximum:
            raise ValueError("DECISION-001 page 必須大於 0，page_size 必須介於 1 到 100")
        return number, size

    def algorithm_version(
        self,
        *,
        name: str,
        version: str,
        configuration: dict[str, Any],
        renderer: str,
        layout: str,
        pairing: str,
        scoring: str,
    ) -> str:
        snapshot = _json(configuration, sort_keys=True)
        digest = sha256(snapshot.encode("utf-8")).hexdigest()
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT id FROM algorithm_versions WHERE algorithm_name=? AND algorithm_version=? AND configuration_hash=?",
                (name[:100], version[:100], digest),
            ).fetchone()
            if row:
                return str(row["id"])
            identifier = str(uuid4())
            connection.execute(
                """INSERT INTO algorithm_versions(id,algorithm_name,algorithm_version,configuration_hash,
                   configuration_snapshot_json,renderer_version,layout_strategy_version,pairing_strategy_version,
                   scoring_strategy_version,created_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    identifier,
                    name[:100],
                    version[:100],
                    digest,
                    snapshot
                    if len(snapshot) <= 20_000
                    else _json(
                        {"truncated": True, "sha256": digest, "keys": sorted(configuration)[:100]},
                        sort_keys=True,
                    ),
                    renderer[:100],
                    layout[:100],
                    pairing[:100],
                    scoring[:100],
                    utc_now(),
                ),
            )
        return identifier

    def create_trace(
        self,
        *,
        execution_mode: str,
        algorithm_version_id: str | None,
        primary_photo_id: str | None,
        secondary_photo_id: str | None = None,
        device_id: str | None = None,
        layout_mode: str | None = None,
        fit_mode: str | None = None,
        candidates: Iterable[dict[str, Any]] = (),
        candidate_count: int = 0,
        eligible_count: int = 0,
        reasons: list[str] | None = None,
        rejections: dict[str, int] | None = None,
        context: dict[str, Any] | None = None,
        duration_ms: int = 0,
        release_id: str | None = None,
        correlation_key: str | None = None,
    ) -> str:
        if execution_mode not in {"production", "shadow", "manual_preview", "test"}:
            raise ValueError("DECISION-001 execution_mode 不合法")
        trace_id, now = str(uuid4()), utc_now()
        # 排名資料只保留前 50；呼叫端不可能意外將十萬張照片寫入資料庫。
        capped = list(candidates)[:50]
        rejection_summary = dict(rejections or {})
        with self.database.transaction() as connection:
            selected_score = next(
                (item.get("adjusted_score") for item in capped if item.get("selected")), None
            )
            connection.execute(
                """INSERT INTO selection_decision_traces(trace_id,device_id,execution_mode,algorithm_version_id,release_id,correlation_key,
                   primary_photo_id,secondary_photo_id,layout_mode,fit_mode,candidate_count,eligible_count,selected_score,
                   decision_reasons_json,rejection_summary_json,context_snapshot_json,duration_ms,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    trace_id,
                    device_id,
                    execution_mode,
                    algorithm_version_id,
                    release_id,
                    (correlation_key or trace_id)[:100],
                    primary_photo_id,
                    secondary_photo_id,
                    layout_mode,
                    fit_mode,
                    max(candidate_count, len(capped)),
                    max(eligible_count, 0),
                    selected_score,
                    _json(reasons or []),
                    _json(rejection_summary),
                    _json(context or {}),
                    max(0, int(duration_ms)),
                    now,
                ),
            )
            for rank, item in enumerate(capped, 1):
                connection.execute(
                    """INSERT OR IGNORE INTO selection_decision_candidates(trace_id,photo_id,rank,base_score,adjusted_score,
                       selected,rejection_code,score_components_json) VALUES (?,?,?,?,?,?,?,?)""",
                    (
                        trace_id,
                        str(item.get("photo_id") or item.get("id") or "") or None,
                        rank,
                        item.get("base_score", item.get("combined_score")),
                        item.get("adjusted_score", item.get("combined_score")),
                        int(bool(item.get("selected", False))),
                        str(item.get("rejection_code") or "") or None,
                        _json(item.get("score_components") or self.score_components(item)),
                    ),
                )
        return trace_id

    @staticmethod
    def score_components(item: dict[str, Any]) -> dict[str, float]:
        semantic = str(item.get("score_kind") or "") == SEMANTIC_SCORE_KIND
        model = float(item.get("ranking_score") or item.get("final_ranking_score") or 0) if semantic else 0.0
        quality = float(item.get("local_candidate_score") or item.get("local_score") or 0)
        return {
            "model_score": model,
            "quality_score": quality,
            "user_preference_adjustment": 0.0,
            "novelty_adjustment": 0.0,
            "diversity_adjustment": 0.0,
            "contextual_adjustment": 0.0,
            "final_score": float(item.get("combined_score") or (model if semantic else quality)),
        }

    def attach_release(self, trace_id: str, release_id: str) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE selection_decision_traces SET release_id=? WHERE trace_id=?", (release_id, trace_id)
            )

    def list_traces(
        self,
        *,
        page: Any = 1,
        page_size: Any = 30,
        device_id: str | None = None,
        mode: str | None = None,
        algorithm_version_id: str | None = None,
        start: str | None = None,
        end: str | None = None,
    ) -> dict[str, Any]:
        number, size = self.pagination(page, page_size)
        clauses, params = ["1=1"], []
        for column, value in (
            ("t.device_id", device_id),
            ("t.execution_mode", mode),
            ("t.algorithm_version_id", algorithm_version_id),
        ):
            if value:
                clauses.append(f"{column}=?")
                params.append(str(value))
        if start:
            clauses.append("t.created_at>=?")
            params.append(str(start))
        if end:
            clauses.append("t.created_at<=?")
            params.append(str(end))
        where = " AND ".join(clauses)
        with self.database.session() as connection:
            total = int(
                connection.execute(
                    f"SELECT COUNT(*) FROM selection_decision_traces t WHERE {where}",  # noqa: S608 -- clauses are fixed literals
                    params,
                ).fetchone()[0]
            )
            rows = connection.execute(
                f"""SELECT t.*,a.algorithm_name,a.algorithm_version,d.name AS device_name
                    FROM selection_decision_traces t LEFT JOIN algorithm_versions a ON a.id=t.algorithm_version_id
                    LEFT JOIN devices d ON d.id=t.device_id WHERE {where}
                    ORDER BY t.created_at DESC,t.id DESC LIMIT ? OFFSET ?""",  # noqa: S608 -- clauses are fixed literals
                params + [size, (number - 1) * size],  # noqa: S608 -- clauses are fixed literals
            ).fetchall()
        return {
            "items": [self._trace_row(row) for row in rows],
            "page": number,
            "page_size": size,
            "total": total,
        }

    def trace(self, trace_id: str) -> dict[str, Any] | None:
        with self.database.session() as connection:
            row = connection.execute(
                "SELECT * FROM selection_decision_traces WHERE trace_id=?", (trace_id,)
            ).fetchone()
            if not row:
                return None
            result = self._trace_row(row)
            candidates = connection.execute(
                "SELECT photo_id,rank,base_score,adjusted_score,selected,rejection_code,score_components_json FROM selection_decision_candidates WHERE trace_id=? ORDER BY rank",
                (trace_id,),
            ).fetchall()
        result["candidate_detail_state"] = "available" if candidates else "not_available"
        result["stored_candidate_count"] = len(candidates)
        result["candidates"] = [
            {
                **dict(item),
                "selected": bool(item["selected"]),
                "score_components": json.loads(item["score_components_json"]),
            }
            for item in candidates
        ]
        return result

    @staticmethod
    def _trace_row(row: Any) -> dict[str, Any]:
        value = dict(row)
        for key in ("decision_reasons_json", "rejection_summary_json", "context_snapshot_json"):
            value[key.removesuffix("_json")] = json.loads(value.pop(key) or "{}")
        return value

    def submit_feedback(
        self, *, user_id: str, payload: dict[str, Any], trace_id: str | None = None
    ) -> dict[str, Any]:
        kind = str(payload.get("feedback_type", "")).upper()
        if kind not in FEEDBACK_TYPES:
            raise ValueError("FEEDBACK-001 不支援的回饋類型")
        photo_id = str(payload.get("photo_id") or "").strip()
        secondary = str(payload.get("secondary_photo_id") or "").strip() or None
        device_id = str(payload.get("device_id") or "").strip() or None
        linked_trace = trace_id or str(payload.get("decision_trace_id") or "").strip() or None
        if kind.startswith("PAIR_") and (not photo_id or not secondary):
            raise ValueError("FEEDBACK-001 配對回饋需要兩張照片")
        if kind in {"LIKE", "DISLIKE", "SKIP_TEMPORARILY", "NEVER_SHOW", "RESTORE"} and not photo_id:
            raise ValueError("FEEDBACK-001 照片回饋需要 photo_id")
        if kind.startswith("LAYOUT_") and not linked_trace:
            raise ValueError("FEEDBACK-001 版型回饋需要 decision_trace_id")
        if kind.startswith("CAPTION_") and not linked_trace:
            raise ValueError("FEEDBACK-001 文案回饋需要 decision_trace_id")
        expires_at = None
        if kind == "SKIP_TEMPORARILY":
            days = int(payload.get("days", 30))
            if not 1 <= days <= 3650:
                raise ValueError("FEEDBACK-001 暫時跳過天數必須介於 1 到 3650")
            expires_at = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
        table = (
            "photo_pair_feedback"
            if kind.startswith("PAIR_")
            else "layout_feedback"
            if kind.startswith("LAYOUT_")
            else "caption_feedback"
            if kind.startswith("CAPTION_")
            else "photo_feedback"
        )
        now, metadata = (
            utc_now(),
            _json(payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}),
        )
        feedback_id: int | None = None
        with self.database.transaction() as connection:
            if table == "photo_feedback":
                if kind == "RESTORE":
                    from inktime.app.repositories.photos import PhotoRepository
                    photo = connection.execute("SELECT * FROM photos WHERE id=?", (photo_id,)).fetchone()
                    if photo is None:
                        raise ValueError("FEEDBACK-001 照片不存在")
                    PhotoRepository.require_restore_allowed(connection, dict(photo))
                # SQLite UNIQUE treats NULL scopes as distinct.  Replace the precise
                # nullable scope explicitly so repeated no-device feedback is idempotent.
                connection.execute(
                    "DELETE FROM photo_feedback WHERE user_id=? AND device_id IS ? AND photo_id=? AND feedback_type=?",
                    (user_id, device_id, photo_id, kind),
                )
                inserted = connection.execute(
                    """INSERT INTO photo_feedback(user_id,device_id,photo_id,decision_trace_id,feedback_type,value,expires_at,metadata_json,created_at,updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (
                        user_id,
                        device_id,
                        photo_id,
                        linked_trace,
                        kind,
                        float(payload.get("value", 1)),
                        expires_at,
                        metadata,
                        now,
                        now,
                    ),
                )
                inserted_id = inserted.lastrowid
                if inserted_id is None:
                    raise RuntimeError("FEEDBACK-002 回饋已寫入但未取得識別碼")
                feedback_id = int(inserted_id)
                if kind == "NEVER_SHOW":
                    connection.execute(
                        "UPDATE photos SET eligible=0,exclusion_status='manually_excluded',reject_reason='USER_EXCLUDED',updated_at=? WHERE id=?",
                        (now, photo_id),
                    )
                elif kind == "RESTORE":
                    connection.execute(
                        "DELETE FROM photo_feedback WHERE photo_id=? AND feedback_type IN ('NEVER_SHOW','SKIP_TEMPORARILY')",
                        (photo_id,),
                    )
                    connection.execute(
                        "UPDATE photos SET eligible=1,exclusion_status='manually_restored',reject_reason=NULL,manual_override=1,updated_at=? WHERE id=?",
                        (now, photo_id),
                    )
                connection.execute(
                    "INSERT INTO activity_events(source,source_id,severity,component,event,message,photo_id,details_json,created_at) VALUES ('feedback',?,'INFO','resilience','feedback_written','使用者回饋已寫入',?,?,?)",
                    (
                        f"{user_id}:{photo_id}:{kind}:{uuid4()}",
                        photo_id,
                        _json({"feedback_type": kind, "device_id": device_id}),
                        now,
                    ),
                )
            elif table == "photo_pair_feedback":
                connection.execute(
                    "DELETE FROM photo_pair_feedback WHERE user_id=? AND device_id IS ? "
                    "AND photo_id=? AND secondary_photo_id IS ? AND feedback_type=?",
                    (user_id, device_id, photo_id, secondary, kind),
                )
                connection.execute(
                    """INSERT INTO photo_pair_feedback(user_id,device_id,photo_id,secondary_photo_id,decision_trace_id,feedback_type,value,expires_at,metadata_json,created_at,updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(user_id,device_id,photo_id,secondary_photo_id,feedback_type) DO UPDATE SET value=excluded.value,expires_at=excluded.expires_at,metadata_json=excluded.metadata_json,updated_at=excluded.updated_at""",
                    (
                        user_id,
                        device_id,
                        photo_id,
                        secondary,
                        linked_trace,
                        kind,
                        float(payload.get("value", 1)),
                        expires_at,
                        metadata,
                        now,
                        now,
                    ),
                )
            elif table == "caption_feedback":
                connection.execute(
                    "DELETE FROM caption_feedback WHERE user_id=? AND device_id IS ? AND decision_trace_id=? AND feedback_type=?",
                    (user_id, device_id, linked_trace, kind),
                )
                connection.execute(
                    """INSERT INTO caption_feedback(user_id,device_id,photo_id,decision_trace_id,feedback_type,
                       value,expires_at,metadata_json,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (user_id, device_id, photo_id or None, linked_trace, kind, float(payload.get("value", 1)),
                     expires_at, metadata, now, now),
                )
            else:
                connection.execute(
                    "DELETE FROM layout_feedback WHERE user_id=? AND device_id IS ? "
                    "AND decision_trace_id IS ? AND feedback_type=?",
                    (user_id, device_id, linked_trace, kind),
                )
                connection.execute(
                    f"""INSERT INTO {table}(user_id,device_id,photo_id,secondary_photo_id,decision_trace_id,feedback_type,value,expires_at,metadata_json,created_at,updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(user_id,device_id,decision_trace_id,feedback_type) DO UPDATE SET value=excluded.value,metadata_json=excluded.metadata_json,updated_at=excluded.updated_at""",  # noqa: S608 -- table selected from fixed feedback-type mapping
                    (  # noqa: S608 -- table selected from fixed feedback-type mapping
                        user_id,
                        device_id,
                        photo_id or None,
                        secondary,
                        linked_trace,
                        kind,
                        float(payload.get("value", 1)),
                        expires_at,
                        metadata,
                        now,
                        now,
                    ),
                )
        return {
            "status": "ok",
            "feedback_id": feedback_id,
            "photo_id": photo_id or None,
            "feedback_type": kind,
            "created_at": now,
            "expires_at": expires_at,
        }

    def delete_feedback(self, feedback_id: int) -> bool:
        with self.database.transaction() as connection:
            row = connection.execute(
                "SELECT photo_id,feedback_type FROM photo_feedback WHERE id=?", (feedback_id,)
            ).fetchone()
            if row is None:
                return False
            if str(row["feedback_type"]) == "NEVER_SHOW" and not connection.execute(
                "SELECT 1 FROM photo_feedback WHERE photo_id=? AND id<>? AND feedback_type='NEVER_SHOW' "
                "AND (expires_at IS NULL OR julianday(expires_at)>julianday('now')) LIMIT 1",
                (row["photo_id"], feedback_id),
            ).fetchone():
                from inktime.app.repositories.photos import PhotoRepository
                photo = connection.execute("SELECT * FROM photos WHERE id=?", (row["photo_id"],)).fetchone()
                if photo is not None and photo["exclusion_status"] == "manually_excluded" and photo["reject_reason"] == "USER_EXCLUDED":
                    try:
                        PhotoRepository.require_restore_allowed(connection, dict(photo))
                    except ValueError:
                        # Removing a personal ban restores an existing review
                        # task, rather than releasing or hiding an unsafe photo.
                        try:
                            details = json.loads(photo["reject_details_json"] or "{}")
                        except (TypeError, ValueError):
                            details = {}
                        if (isinstance(details, dict) and details.get("decision") == "pending_review"
                                and PhotoRepository.current_v6_display_risk(connection, str(row["photo_id"])) is None):
                            PhotoRepository._apply_content_review(connection, str(row["photo_id"]), details, utc_now())
                    else:
                        connection.execute(
                            "UPDATE photos SET eligible=1,exclusion_status='manually_restored',reject_reason=NULL,manual_override=1,updated_at=? WHERE id=?",
                            (utc_now(), row["photo_id"]),
                        )
            connection.execute("DELETE FROM photo_feedback WHERE id=?", (feedback_id,))
        return True

    def preference_adjustment(self, photo_id: str, *, user_id: str | None = None) -> float:
        clauses, params = ["photo_id=?", "(expires_at IS NULL OR expires_at>?)"], [photo_id, utc_now()]
        if user_id:
            clauses.append("user_id=?")
            params.append(user_id)
        with self.database.session() as connection:
            rows = connection.execute(
                "SELECT feedback_type,value FROM photo_feedback WHERE " + " AND ".join(clauses),  # noqa: S608 -- clauses are fixed literals
                params,
            ).fetchall()
        weights = {"LIKE": 8, "DISLIKE": -8, "SKIP_TEMPORARILY": -30, "NEVER_SHOW": -1000, "RESTORE": 0}
        return sum(weights.get(str(row["feedback_type"]), 0) * float(row["value"]) for row in rows)

    def preference_adjustments(self, photo_ids: Iterable[str]) -> dict[str, float]:
        """以一個有索引的 bounded query 取得選片加權，不逐張開 SQLite 連線。"""
        identifiers = list(dict.fromkeys(str(value) for value in photo_ids if str(value)))
        if not identifiers:
            return {}
        with self.database.session() as connection:
            rows = connection.execute(
                "SELECT photo_id,feedback_type,value FROM photo_feedback "
                "WHERE photo_id IN (SELECT value FROM json_each(?)) "
                "AND (expires_at IS NULL OR julianday(expires_at)>julianday(?))",
                (json.dumps(identifiers), utc_now()),
            ).fetchall()
        weights = {"LIKE": 8, "DISLIKE": -8, "SKIP_TEMPORARILY": -30, "NEVER_SHOW": -1000, "RESTORE": 0}
        result = {identifier: 0.0 for identifier in identifiers}
        for row in rows:
            result[str(row["photo_id"])] += weights.get(str(row["feedback_type"]), 0) * float(row["value"])
        return result

    def shadow_config(self) -> dict[str, Any]:
        with self.database.session() as connection:
            row = connection.execute("SELECT * FROM shadow_config WHERE id=1").fetchone()
        result = dict(row)
        result["enabled"] = bool(result["enabled"])
        result["generate_preview"] = bool(result["generate_preview"])
        result["device_ids"] = json.loads(result.pop("device_ids_json"))
        return result

    def update_shadow_config(self, payload: dict[str, Any], *, user_id: str) -> dict[str, Any]:
        current = self.shadow_config()
        if json_bool(payload, "generate_preview", default=False, error_prefix="SHADOW-001"):
            raise ValueError("SHADOW-001 Shadow 預覽產出與清理尚未支援，請將 generate_preview 設為 false")
        percent = json_int(
            payload,
            "sample_percent",
            default=int(current["sample_percent"]),
            minimum=10,
            maximum=100,
            error_prefix="SHADOW-001",
        )
        if percent not in {10, 25, 50, 100}:
            raise ValueError("SHADOW-001 抽樣比例只支援 10、25、50、100")
        device_ids = payload.get("device_ids", current["device_ids"])
        if not isinstance(device_ids, list) or any(
            not isinstance(value, str) or not value for value in device_ids
        ):
            raise ValueError("SHADOW-001 device_ids 必須是裝置 ID 陣列")
        values = (
            int(
                json_bool(
                    payload,
                    "enabled",
                    default=bool(current["enabled"]),
                    error_prefix="SHADOW-001",
                )
            ),
            payload.get("algorithm_version_id", current["algorithm_version_id"]),
            _json(list(dict.fromkeys(device_ids))),
            percent,
            json_int(
                payload,
                "daily_max_runs",
                default=int(current["daily_max_runs"]),
                minimum=1,
                maximum=1000,
                error_prefix="SHADOW-001",
            ),
            0,
            json_int(
                payload,
                "preview_retention_days",
                default=int(current["preview_retention_days"]),
                minimum=1,
                maximum=365,
                error_prefix="SHADOW-001",
            ),
            user_id,
            utc_now(),
        )
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE shadow_config SET enabled=?,algorithm_version_id=?,device_ids_json=?,sample_percent=?,daily_max_runs=?,generate_preview=?,preview_retention_days=?,updated_by=?,updated_at=? WHERE id=1",
                values,
            )
        return self.shadow_config()

    def queue(self, device_id: str, *, online_due_at: str | None = None) -> dict[str, Any] | None:
        with self.database.transaction(immediate=False) as connection:
            head = connection.execute(
                "SELECT * FROM device_content_queues WHERE device_id=?", (device_id,)
            ).fetchone()
            if not head:
                return None
            if online_due_at is None:
                items = connection.execute(
                    "SELECT * FROM device_content_queue_items WHERE device_id=? ORDER BY position,id", (device_id,),
                ).fetchall()
            else:
                items = connection.execute(
                    "SELECT * FROM device_content_queue_items WHERE device_id=? AND delivery_mode='online_queue' "
                    "AND status IN ('READY','AVAILABLE','DOWNLOADED','ACKNOWLEDGED') "
                    "AND (display_after IS NULL OR julianday(display_after)<=julianday(?)) "
                    "AND (expires_at IS NULL OR julianday(expires_at)>julianday(?)) "
                    "ORDER BY priority DESC,position,id LIMIT 256", (device_id, online_due_at, online_due_at),
                ).fetchall()
        return {"queue": dict(head), "items": [dict(item) for item in items]}

    @staticmethod
    def _ensure_locked(connection, device_id, depth):
        if depth is not None and not 1 <= int(depth) <= 24:
            raise ValueError("QUEUE-001 Queue 深度必須介於 1 到 24")
        if not connection.execute("SELECT 1 FROM devices WHERE id=? AND enabled=1", (device_id,)).fetchone():
            raise KeyError(device_id)
        connection.execute(
            "INSERT OR IGNORE INTO device_content_queues(device_id,depth,updated_at) VALUES (?,?,?)",
            (device_id, depth or 3, utc_now()),
        )
        if depth is not None:
            connection.execute(
                "UPDATE device_content_queues SET depth=?,updated_at=? WHERE device_id=? AND depth<>?",
                (depth, utc_now(), device_id, depth),
            )

    def ensure_queue(self, device_id: str, *, depth: int | None = None, request_key=None) -> dict[str, Any]:
        with self.database.transaction() as connection:
            prior = None
            if request_key:
                prior = connection.execute(
                    "SELECT depth FROM queue_depth_requests WHERE device_id=? AND request_key=?",
                    (device_id, request_key),
                ).fetchone()
                if (prior and prior["depth"] != depth) or connection.execute(
                    "SELECT 1 FROM device_content_queue_items WHERE device_id=? AND idempotency_key=?",
                    (device_id, request_key),
                ).fetchone():
                    raise ValueError("IDEMPOTENCY_CONFLICT")
            if not prior:
                self._ensure_locked(connection, device_id, depth)
                if request_key:
                    connection.execute("INSERT INTO queue_depth_requests VALUES (?,?,?)",
                                       (device_id, request_key, depth))
        return self.queue(device_id) or {}

    @staticmethod
    def _queue_timestamp(value):
        if value is None:
            return None
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                raise ValueError
            return parsed.astimezone(timezone.utc).isoformat()
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValueError("QUEUE-005 時間必須包含時區") from exc

    def enqueue_release(
        self,
        *,
        device_id: str,
        release_id: str,
        position: int | None = None,
        priority: int = 100,
        display_after: str | None = None,
        expires_at: str | None = None,
        idempotency_key: str | None = None,
        delivery_mode: str = "online_queue",
        offline_prefetch_allowed: bool = False,
        offline_slot: str | None = None,
        ack_deadline: str | None = None,
        offline_schedule_id: str | None = None,
        terminal_ack_retention: str | None = None,
        requested_depth: int | None = None,
        ensure: bool = False,
    ) -> dict[str, Any]:
        display_after = self._queue_timestamp(display_after)
        expires_at = self._queue_timestamp(expires_at)
        if display_after and expires_at and display_after >= expires_at:
            raise ValueError("QUEUE-005 到期必須晚於開始時間")
        item_id, now = str(uuid4()), utc_now()
        idempotency_key = str(idempotency_key or "").strip() or None
        if idempotency_key and len(idempotency_key) > 256:
            raise ValueError("QUEUE-005 Idempotency-Key 過長")
        if delivery_mode not in {"online_queue", "offline_schedule"}:
            raise ValueError("QUEUE-005 delivery_mode 不合法")
        if delivery_mode == "online_queue" and offline_prefetch_allowed:
            raise ValueError("QUEUE-005 一般 online Queue 不得標記 offline_prefetch_allowed")
        if delivery_mode == "offline_schedule" and not offline_prefetch_allowed:
            raise ValueError("QUEUE-005 offline Schedule Queue 必須標記 offline_prefetch_allowed")
        if delivery_mode == "offline_schedule" and not str(offline_schedule_id or "").strip():
            raise ValueError("QUEUE-005 offline Schedule Queue 必須綁定 offline_schedule_id")
        if delivery_mode == "online_queue" and offline_schedule_id is not None:
            raise ValueError("QUEUE-005 online Queue 不得綁定 offline_schedule_id")
        with self.database.transaction() as connection:
            if idempotency_key:
                if connection.execute("SELECT 1 FROM queue_depth_requests WHERE device_id=? AND request_key=?",
                                      (device_id, idempotency_key)).fetchone():
                    raise ValueError("IDEMPOTENCY_CONFLICT")
                prior = connection.execute(
                    "SELECT * FROM device_content_queue_items WHERE device_id=? AND idempotency_key=?",
                    (device_id, idempotency_key),
                ).fetchone()
                if prior:
                    expected = {"request_depth": requested_depth, "release_id": release_id, "priority": max(1, min(int(priority), 1000)),
                                "display_after": display_after, "expires_at": expires_at,
                                "delivery_mode": delivery_mode, "offline_prefetch_allowed": int(offline_prefetch_allowed),
                                "offline_slot": offline_slot, "ack_deadline": ack_deadline,
                                "offline_schedule_id": offline_schedule_id, "terminal_ack_retention": terminal_ack_retention}
                    if any(prior[key] != value for key, value in expected.items()) or (
                        position is not None and int(prior["position"]) != position
                    ):
                        raise ValueError("IDEMPOTENCY_CONFLICT")
                    return dict(prior)
            if ensure:
                self._ensure_locked(connection, device_id, requested_depth)
            queue = connection.execute(
                "SELECT depth FROM device_content_queues WHERE device_id=?", (device_id,)
            ).fetchone()
            if not queue:
                raise ValueError("QUEUE-001 必須先建立裝置 Queue")
            if delivery_mode == "offline_schedule":
                device = connection.execute(
                    "SELECT delivery_mode,offline_prefetch_allowed FROM devices WHERE id=?", (device_id,)
                ).fetchone()
                if not device or str(device["delivery_mode"]) != "inktime_offline_schedule" or not bool(device["offline_prefetch_allowed"]):
                    raise ValueError("QUEUE-005 裝置未啟用離線排程或 Prefetch")
                schedule_owner = connection.execute(
                    "SELECT 1 FROM device_offline_schedules WHERE id=? AND device_id=?",
                    (str(offline_schedule_id), device_id),
                ).fetchone()
                if schedule_owner is None:
                    raise ValueError("QUEUE-005 offline_schedule_id 不屬於此裝置")
            else:
                device = connection.execute(
                    "SELECT delivery_mode FROM devices WHERE id=?", (device_id,)
                ).fetchone()
                if device is None:
                    raise KeyError(device_id)
                if str(device["delivery_mode"]) == "inktime_offline_schedule":
                    raise ValueError("QUEUE-005 Enhanced offline 裝置不得接收 online Queue")
            compatible = connection.execute(
                """SELECT 1 FROM releases r JOIN devices d ON d.id=?
                WHERE r.id=? AND (r.status='published' OR
                    (r.status='superseded' AND r.reconciliation_status='ok'))
                  AND r.reconciliation_status NOT IN ('payload_pruned','payload_missing')
                  AND r.render_profile=d.panel_profile""",
                (device_id, release_id),
            ).fetchone()
            if not compatible:
                raise ValueError("QUEUE-002 Release 不存在或不是已發布狀態")
            duplicate = connection.execute(
                "SELECT * FROM device_content_queue_items WHERE device_id=? AND release_id=? AND status IN ('PENDING','READY','AVAILABLE','DOWNLOADED','ACKNOWLEDGED')",
                (device_id, release_id),
            ).fetchone()
            if duplicate:
                return dict(duplicate)
            if delivery_mode == "offline_schedule":
                raise ValueError("QUEUE-005 offline Slot 只能由 prepare_day() 建立")
            active = int(
                connection.execute(
                    "SELECT COUNT(*) FROM device_content_queue_items WHERE device_id=? AND delivery_mode='online_queue' AND status IN ('PENDING','READY','AVAILABLE','DOWNLOADED','ACKNOWLEDGED')",
                    (device_id,),
                ).fetchone()[0]
            ) if delivery_mode == "online_queue" else 0
            while active >= int(queue["depth"]):
                evicted = connection.execute(
                    "UPDATE device_content_queue_items SET status='CANCELLED',updated_at=? WHERE id=(SELECT id FROM device_content_queue_items WHERE device_id=? AND delivery_mode='online_queue' AND status IN ('PENDING','READY','AVAILABLE') ORDER BY priority ASC,position DESC,id DESC LIMIT 1)",
                    (now, device_id),
                )
                if evicted.rowcount != 1:
                    raise ValueError("QUEUE-005 已達佇列深度且沒有可淘汰項目")
                active -= 1
            assigned_position = position or int(
                connection.execute(
                    "SELECT COALESCE(MAX(position),0)+1 FROM device_content_queue_items WHERE device_id=?",
                    (device_id,),
                ).fetchone()[0]
            )
            connection.execute(
                "INSERT INTO device_content_queue_items(id,device_id,release_id,position,priority,display_after,expires_at,status,idempotency_key,delivery_mode,offline_prefetch_allowed,offline_slot,ack_deadline,terminal_ack_retention,offline_schedule_id,created_at,updated_at,request_depth) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    item_id,
                    device_id,
                    release_id,
                    assigned_position,
                    max(1, min(int(priority), 1000)),
                    display_after,
                    expires_at,
                    "READY",
                    idempotency_key,
                    delivery_mode,
                    int(bool(offline_prefetch_allowed)),
                    offline_slot,
                    ack_deadline,
                    terminal_ack_retention,
                    offline_schedule_id,
                    now,
                    now,
                    requested_depth,
                ),
            )
            connection.execute(
                "UPDATE device_content_queues SET queue_version=queue_version+1,next_queued_release_id=?,updated_at=? WHERE device_id=?",
                (release_id, now, device_id),
            )
        result = dict(self._queue_item(item_id))
        log_event(
            LOGGER,
            logging.INFO,
            "Release enqueued for device",
            event="queue_item_enqueued",
            device_id=device_id,
            queue_item_id=item_id,
            release_id=release_id,
            operation="device_queue",
            details={"priority": int(priority), "delivery_mode": delivery_mode},
        )
        return result

    def downloadable_item(self, device_id: str, item_id: str):
        with self.database.session() as connection:
            return connection.execute(
                "SELECT i.release_id FROM device_content_queue_items i "
                "JOIN device_content_queues q ON q.device_id=i.device_id "
                "WHERE i.id=? AND i.device_id=? AND i.status NOT IN ('CANCELLED','EXPIRED','FAILED') "
                "AND (i.expires_at IS NULL OR julianday(i.expires_at)>julianday('now'))",
                (item_id, device_id),
            ).fetchone()

    def _queue_item(self, item_id: str):
        with self.database.session() as connection:
            return connection.execute(
                "SELECT * FROM device_content_queue_items WHERE id=?", (item_id,)
            ).fetchone()

    def queue_ack(self, *, device_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        raw_item_id = payload.get("queue_item_id")
        raw_event = payload.get("event")
        raw_key = payload.get("idempotency_key")
        item_id = raw_item_id if type(raw_item_id) is str else ""
        event = raw_event if type(raw_event) is str else ""
        key = raw_key.strip() if type(raw_key) is str else ""
        if (
            event not in QUEUE_EVENTS
            or not item_id
            or len(item_id) > 128
            or not key
            or len(key) > 128
        ):
            raise ValueError("QUEUE-001 ACK 缺少 queue_item_id、event 或 idempotency_key")
        queue_version = json_int(
            payload,
            "queue_version",
            required=True,
            minimum=0,
            maximum=2_147_483_647,
            error_prefix="QUEUE-001",
        )
        now = utc_now()
        with self.database.transaction() as connection:
            item = connection.execute(
                "SELECT * FROM device_content_queue_items WHERE id=? AND device_id=?", (item_id, device_id)
            ).fetchone()
            if not item:
                raise PermissionError("QUEUE-002 Queue Item 不屬於此裝置")
            if "release_id" in payload and str(payload["release_id"]) != str(item["release_id"]):
                raise ValueError("QUEUE-005 ACK release_id 身分不一致")
            existing_event = connection.execute(
                "SELECT device_id,payload_json FROM device_content_queue_events "
                "WHERE queue_item_id=? AND event_type=? AND idempotency_key=?",
                (item_id, event, key),
            ).fetchone()
            if existing_event:
                try:
                    stored_payload = json.loads(str(existing_event["payload_json"] or "{}"))
                except (TypeError, ValueError, json.JSONDecodeError):
                    stored_payload = {}
                incoming_release = str(payload.get("release_id", "")).strip()
                stored_release = str(stored_payload.get("release_id", "")).strip()
                if incoming_release and incoming_release != stored_release:
                    raise ValueError("QUEUE-005 ACK replay release_id 身分不一致")
                if (bool(payload.get("display_skipped")) != bool(stored_payload.get("display_skipped"))
                        or (payload.get("skip_reason") or "") != (stored_payload.get("skip_reason") or "")):
                    raise ValueError("QUEUE-005 ACK replay 顯示結果不一致")
                for field in ("queue_version", "ack_mode", "event_epoch", "error_code"):
                    # Legacy retries can omit the original display timestamp.
                    if field == "event_epoch" and field not in payload:
                        continue
                    if stored_payload.get(field) != payload.get(field):
                        raise ValueError("QUEUE-005 ACK replay 事件內容不一致")
                if str(existing_event["device_id"]) != device_id:
                    raise PermissionError("QUEUE-002 ACK replay 裝置身分不一致")
                if should_log_rate_limited(
                    f"queue-ack-duplicate:{device_id}:{event}", interval_seconds=30
                ):
                    log_event(
                        LOGGER,
                        logging.DEBUG,
                        "Duplicate queue ACK accepted idempotently",
                        event="queue_ack_duplicate",
                        device_id=device_id,
                        queue_item_id=item_id,
                        operation="queue_ack",
                        details={"ack_event": event},
                    )
                return {"status": "ok", "queue_item_id": item_id, "event": event, "idempotent": True}
            queue = connection.execute(
                "SELECT queue_version,current_release_id,current_displayed_at,last_known_good_release_id,last_known_good_displayed_at FROM device_content_queues WHERE device_id=?",
                (device_id,),
            ).fetchone()
            prior_download_evidence = bool(item["downloaded_at"])
            if not prior_download_evidence:
                prior_download_evidence = bool(
                    connection.execute(
                        """
                        SELECT 1 FROM device_content_queue_events
                        WHERE queue_item_id=? AND event_type IN ('DOWNLOAD_COMPLETED','HASH_VERIFIED')
                        LIMIT 1
                        """,
                        (item_id,),
                    ).fetchone()
                )
            delayed_terminal = (
                event in {"DISPLAY_COMPLETED", "DISPLAY_FAILED"}
                and str(payload.get("ack_mode", "")) == "delayed_terminal"
                and str(item["delivery_mode"]) == "offline_schedule"
                and bool(item["offline_prefetch_allowed"])
                and bool(item["offline_schedule_id"])
                and (
                    str(item["status"]) in {"ACKNOWLEDGED", "DISPLAYED"}
                    or (str(item["status"]) == "CANCELLED" and prior_download_evidence)
                )
                and "release_id" in payload
                and str(payload.get("release_id")) == str(item["release_id"])
                and item["terminal_ack_retention"] is not None
                and str(item["terminal_ack_retention"]) >= now
            )
            stale_progress_ack = False
            if (
                queue is not None
                and queue_version < int(queue["queue_version"])
                and not delayed_terminal
                and str(payload.get("ack_mode", "")) != "delayed_terminal"
            ):
                stale_progress_ack = bool(
                    prior_download_evidence
                    and event
                    in {
                        "DOWNLOAD_COMPLETED",
                        "HASH_VERIFIED",
                        "DISPLAY_STARTED",
                        "DISPLAY_COMPLETED",
                        "DISPLAY_FAILED",
                    }
                )
            if queue is None or (
                int(queue["queue_version"]) != queue_version
                and not (delayed_terminal and queue_version <= int(queue["queue_version"]))
                and not stale_progress_ack
            ):
                raise ValueError("QUEUE-003 ACK Queue 版本已過期")
            if not delayed_terminal and event not in QUEUE_ALLOWED_EVENTS.get(str(item["status"]), set()):
                raise ValueError("QUEUE-004 ACK 狀態轉移不合法")
            if payload.get("event_epoch") is not None and not delayed_terminal:
                raise ValueError("QUEUE-005 event_epoch 僅可用於 delayed_terminal ACK")
            event_at = now
            timestamp_source = "server_fallback"
            device_zone = connection.execute("SELECT timezone FROM devices WHERE id=?", (device_id,)).fetchone()
            try:
                device_tz = DeviceZoneInfo(str(device_zone[0] or "UTC"))
            except (ValueError, KeyError):
                device_tz = DeviceZoneInfo("UTC")
            history_date = datetime.fromisoformat(now).astimezone(device_tz).date().isoformat()
            if delayed_terminal:
                slot = connection.execute(
                    """
                    SELECT s.show_at,os.target_date,os.timezone
                    FROM device_offline_schedule_slots s
                    JOIN device_offline_schedules os ON os.id=s.schedule_id
                    WHERE s.queue_item_id=? AND s.schedule_id=?
                    LIMIT 1
                    """,
                    (item_id, str(item["offline_schedule_id"])),
                ).fetchone()
                if slot is None:
                    raise ValueError("QUEUE-005 delayed_terminal 缺少離線 Slot 身分")
                history_date = str(slot["target_date"])
                if payload.get("event_epoch") is not None:
                    event_epoch = json_int(
                        payload,
                        "event_epoch",
                        required=True,
                        minimum=1,
                        maximum=4_102_444_800,
                        error_prefix="QUEUE-005",
                    )
                    try:
                        event_dt = datetime.fromtimestamp(event_epoch, timezone.utc)
                        show_at = datetime.fromisoformat(str(slot["show_at"]))
                        retention = datetime.fromisoformat(str(item["terminal_ack_retention"]))
                    except (TypeError, ValueError, OverflowError) as exc:
                        raise ValueError("QUEUE-005 event_epoch 時間格式不合法") from exc
                    server_now = datetime.fromisoformat(now)
                    skew = timedelta(minutes=10)
                    if (
                        event_dt > server_now + skew
                        or event_dt < show_at - skew
                        or event_dt > retention
                    ):
                        raise ValueError("QUEUE-005 event_epoch 超出離線顯示時間範圍")
                    event_at = event_dt.isoformat()
                    timestamp_source = "device_event"
            connection.execute(
                "INSERT INTO device_content_queue_events(queue_item_id,device_id,event_type,idempotency_key,payload_json,created_at) VALUES (?,?,?,?,?,?)",
                (
                    item_id,
                    device_id,
                    event,
                    key,
                    _json({k: v for k, v in payload.items() if k not in {"token", "authorization"}}),
                    now,
                ),
            )
            status = str(item["status"]) if str(item["status"]) == "CANCELLED" and delayed_terminal else QUEUE_STATUS_FOR_EVENT[event]
            displayed_at = event_at if event == "DISPLAY_COMPLETED" else None
            connection.execute(
                "UPDATE device_content_queue_items SET status=?,downloaded_at=CASE WHEN ? IN ('DOWNLOAD_COMPLETED','HASH_VERIFIED') THEN ? ELSE downloaded_at END,displayed_at=COALESCE(displayed_at,?),retry_count=retry_count+CASE WHEN ?='DISPLAY_FAILED' THEN 1 ELSE 0 END,last_error_code=?,updated_at=? WHERE id=?",
                (
                    status,
                    event,
                    now,
                    displayed_at,
                    event,
                    str(payload.get("error_code", ""))[:64] or None,
                    now,
                    item_id,
                ),
            )
            if event == "DISPLAY_COMPLETED":
                # DISPLAY_COMPLETED is ordered by the event's actual display
                # time, not by ACK arrival order or release identity.  A
                # legacy pointer without a timestamp is advanced once so the
                # new ordering contract can take effect safely.
                incoming_displayed_at = datetime.fromisoformat(str(event_at))
                if incoming_displayed_at.tzinfo is None:
                    incoming_displayed_at = incoming_displayed_at.replace(tzinfo=timezone.utc)
                incoming_displayed_at = incoming_displayed_at.astimezone(timezone.utc)
                current_release_id = str(queue["current_release_id"] or "")
                current_displayed_at = str(queue["current_displayed_at"] or "")
                should_advance_pointer = not current_release_id or not current_displayed_at
                if current_displayed_at and current_release_id:
                    try:
                        current_displayed = datetime.fromisoformat(current_displayed_at)
                    except (TypeError, ValueError) as exc:
                        raise ValueError("QUEUE-005 current pointer displayed_at 格式不合法") from exc
                    if current_displayed.tzinfo is None:
                        current_displayed = current_displayed.replace(tzinfo=timezone.utc)
                    current_displayed = current_displayed.astimezone(timezone.utc)
                    if incoming_displayed_at > current_displayed:
                        should_advance_pointer = True
                    elif incoming_displayed_at == current_displayed and current_release_id != str(item["release_id"]):
                        raise ValueError("QUEUE-005 相同 displayed_at 不可綁定不同 Release")
                if item["displayed_at"] or (stale_progress_ack and current_release_id and not delayed_terminal):
                    should_advance_pointer = False
                if should_advance_pointer:
                    connection.execute(
                        "UPDATE device_content_queues SET current_release_id=?,current_displayed_at=?,last_known_good_release_id=?,last_known_good_displayed_at=?,updated_at=? WHERE device_id=?",
                        (item["release_id"], event_at, item["release_id"], event_at, now, device_id),
                    )
                release = connection.execute(
                    "SELECT manifest_json FROM releases WHERE id=?", (item["release_id"],)
                ).fetchone()
                try:
                    manifest = json.loads(str(release["manifest_json"])) if release else {}
                except (TypeError, ValueError, json.JSONDecodeError):
                    manifest = {}
                from inktime.app.domain.rendering.release_sources import release_source_photo_ids, release_source_content_hashes
                frozen_hashes = release_source_content_hashes(manifest)

                for photo_id in release_source_photo_ids(manifest):
                    if (
                        photo_id
                        and connection.execute("SELECT 1 FROM photos WHERE id=?", (photo_id,)).fetchone()
                    ):
                        connection.execute(
                            """INSERT INTO display_history(photo_id,history_date,selection_method,release_id,displayed_at,metadata_json)
                            SELECT ?,?,'device_queue_ack',?,?,? WHERE NOT EXISTS
                            (SELECT 1 FROM display_history WHERE photo_id=? AND release_id=? AND selection_method='device_queue_ack'
                             AND json_extract(metadata_json,'$.queue_item_id')=?)""",
                            (
                                photo_id,
                                history_date,
                                item["release_id"],
                                event_at,
                                _json(
                                    {
                                        "device_id": device_id,
                                        "queue_item_id": item_id,
                                        "timestamp_source": timestamp_source,
                                        "content_sha256": frozen_hashes.get(photo_id),
                                    }
                                ),
                                photo_id,
                                item["release_id"],
                                item_id,
                            ),
                        )
            self._record_rollout_ack_locked(connection, item_id, device_id, event, payload, now)
        log_event(
            LOGGER,
            logging.INFO if event in {"DISPLAY_COMPLETED", "DISPLAY_FAILED"} else logging.DEBUG,
            "Device queue ACK committed",
            event="queue_ack_committed",
            device_id=device_id,
            queue_item_id=item_id,
            operation="queue_ack",
            details={"ack_event": event, "delayed_terminal": delayed_terminal},
        )
        return {"status": "ok", "queue_item_id": item_id, "event": event, "delayed_terminal": delayed_terminal}

    def retention_policies(self) -> list[dict[str, Any]]:
        with self.database.session() as connection:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM data_retention_policies ORDER BY data_type"
                ).fetchall()
            ]

    def update_retention(self, data_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        allowed = {row["data_type"] for row in self.retention_policies()}
        if data_type not in allowed:
            raise KeyError(data_type)
        current = next(row for row in self.retention_policies() if row["data_type"] == data_type)
        if any(payload.get(key) is not None for key in ("maximum_items", "maximum_bytes")):
            raise ValueError("RETENTION-001 目前僅支援依天數清理，數量與容量上限尚未支援")
        days, batch = (
            json_int(
                payload,
                "retention_days",
                default=int(current["retention_days"]),
                minimum=1,
                maximum=36500,
                error_prefix="RETENTION-001",
            ),
            json_int(
                payload,
                "cleanup_batch_size",
                default=int(current["cleanup_batch_size"]),
                minimum=1,
                maximum=1000,
                error_prefix="RETENTION-001",
            ),
        )
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE data_retention_policies SET enabled=?,retention_days=?,maximum_items=?,maximum_bytes=?,minimum_items_to_keep=?,cleanup_batch_size=?,dry_run=?,updated_at=? WHERE data_type=?",
                (
                    int(
                        json_bool(
                            payload,
                            "enabled",
                            default=bool(current["enabled"]),
                            error_prefix="RETENTION-001",
                        )
                    ),
                    days,
                    nullable_json_int(
                        payload,
                        "maximum_items",
                        default=current["maximum_items"],
                        minimum=0,
                        maximum=9_223_372_036_854_775_807,
                        error_prefix="RETENTION-001",
                    ),
                    nullable_json_int(
                        payload,
                        "maximum_bytes",
                        default=current["maximum_bytes"],
                        minimum=0,
                        maximum=9_223_372_036_854_775_807,
                        error_prefix="RETENTION-001",
                    ),
                    json_int(
                        payload,
                        "minimum_items_to_keep",
                        default=int(current["minimum_items_to_keep"]),
                        minimum=0,
                        maximum=9_223_372_036_854_775_807,
                        error_prefix="RETENTION-001",
                    ),
                    batch,
                    int(
                        json_bool(
                            payload,
                            "dry_run",
                            default=bool(current["dry_run"]),
                            error_prefix="RETENTION-001",
                        )
                    ),
                    utc_now(),
                    data_type,
                ),
            )
        return next(row for row in self.retention_policies() if row["data_type"] == data_type)

    def cleanup(self, *, dry_run: bool = True) -> dict[str, Any]:
        with self.database.operation_lock("retention-cleanup"):
            with self.database.transaction(operation="retention_interrupted") as connection:
                connection.execute(
                    "UPDATE data_cleanup_runs SET status='failed',completed_at=?,error_code='RETENTION-CLEANUP-FAILED' "
                    "WHERE status='running'", (utc_now(),),
                )
            return self._cleanup_owned(dry_run=dry_run)

    def _cleanup_owned(self, *, dry_run: bool = True) -> dict[str, Any]:
        run_id, now = str(uuid4()), utc_now()
        summary: dict[str, int] = {}
        outcomes: dict[str, str] = {}
        mapping = {
            "decision_trace": ("selection_decision_traces", "created_at", "id"),
            "decision_candidate": ("selection_decision_candidates", "id", "id"),
            "queue_event": ("device_content_queue_events", "created_at", "id"),
            "device_event": ("device_events", "created_at", "id"),
            "job_log": ("job_events", "created_at", "id"),
            "maintenance_job": ("jobs", "completed_at", "id"),
            "scan_history": ("scan_runs", "completed_at", "id"),
            "idempotency_snapshot": ("idempotency_requests", "updated_at", "scope_key"),
            "api_usage": ("api_usage", "started_at", "id"),
            "ai_trace": ("ai_trace_runs", "created_at", "trace_id"),
        }
        with self.database.transaction(operation="retention_cleanup_run") as connection:
            connection.execute(
                "INSERT INTO data_cleanup_runs(id,started_at,dry_run,status) VALUES (?,?,?,?)",
                (run_id, now, int(dry_run), "running"),
            )
        try:
            with self.database.session() as connection:
                policies = [
                    dict(row)
                    for row in connection.execute(
                        "SELECT * FROM data_retention_policies WHERE enabled=1 "
                        "ORDER BY CASE WHEN data_type='api_usage' THEN 0 ELSE 1 END,data_type"
                    ).fetchall()
                ]
            for selected_policy in policies:
                spec = mapping.get(selected_policy["data_type"])
                if not spec:
                    continue
                table, time_column, id_column = spec
                with self.database.transaction(operation="retention_cleanup_policy") as connection:
                    policy = connection.execute(
                        "SELECT * FROM data_retention_policies WHERE data_type=? AND enabled=1",
                        (selected_policy["data_type"],),
                    ).fetchone()
                    if policy is None:
                        continue
                    if not dry_run and bool(policy["dry_run"]):
                        next_summary = {**summary, policy["data_type"]: 0}
                        next_outcomes = {**outcomes, policy["data_type"]: "skipped"}
                        # last_run_at means the policy was evaluated successfully;
                        # automatic observation-only skips are evaluations, not deletes.
                        connection.execute(
                            "UPDATE data_retention_policies SET last_run_at=? WHERE data_type=? AND enabled=1",
                            (now, policy["data_type"]),
                        )
                        connection.execute(
                            "UPDATE data_cleanup_runs SET summary_json=? WHERE id=? AND status='running'",
                            (_json({**next_summary, "_outcomes": next_outcomes}), run_id),
                        )
                        summary, outcomes = next_summary, next_outcomes
                        continue
                    cutoff = (
                        datetime.now(timezone.utc) - timedelta(days=int(policy["retention_days"]))
                    ).isoformat()
                    if table == "jobs":
                        # Only small successful maintenance jobs. A linked receipt, item
                        # error, retry, queue identity or outstanding log pins the job.
                        ids = connection.execute("""
                            SELECT j.id FROM jobs j WHERE j.status='completed' AND j.completed_at<?
                              AND j.kind IN ('backup','cleanup','scan') AND j.dedupe_key IS NULL
                              AND j.total_items<=1 AND j.failed_items=0 AND j.spent=0
                              AND NOT EXISTS (SELECT 1 FROM job_items i WHERE i.job_id=j.id AND
                                  (i.status<>'completed' OR i.photo_id IS NOT NULL OR EXISTS
                                   (SELECT 1 FROM test_assignment_commits c WHERE c.item_id=i.id)))
                              AND NOT EXISTS (SELECT 1 FROM job_errors WHERE job_id=j.id)
                              AND NOT EXISTS (SELECT 1 FROM job_events WHERE job_id=j.id)
                              AND NOT EXISTS (SELECT 1 FROM activity_events WHERE job_id=j.id)
                              AND NOT EXISTS (SELECT 1 FROM api_usage WHERE job_id=j.id)
                              AND NOT EXISTS (SELECT 1 FROM usage_cost_archive WHERE job_id=j.id)
                              AND NOT EXISTS (SELECT 1 FROM budget_reservations WHERE job_id=j.id)
                              AND NOT EXISTS (SELECT 1 FROM photo_analysis WHERE job_id=j.id)
                              AND NOT EXISTS (SELECT 1 FROM analysis_request_outcomes WHERE job_id=j.id)
                              AND NOT EXISTS (SELECT 1 FROM ai_trace_runs WHERE job_id=j.id)
                              AND NOT EXISTS (SELECT 1 FROM analysis_batches WHERE job_id=j.id)
                              AND NOT EXISTS (SELECT 1 FROM render_input_leases WHERE job_id=j.id)
                              AND NOT EXISTS (SELECT 1 FROM analysis_batch_retry_authorizations WHERE retry_job_id=j.id)
                              AND NOT EXISTS (SELECT 1 FROM seasonal_analysis_tasks WHERE job_id=j.id)
                              AND NOT EXISTS (SELECT 1 FROM seasonal_rerun_confirmations WHERE job_id=j.id)
                              AND NOT EXISTS (SELECT 1 FROM analysis_backfill_tasks WHERE job_id=j.id)
                              AND NOT EXISTS (SELECT 1 FROM openai_backfill_control WHERE resume_job_id=j.id)
                              AND NOT EXISTS (SELECT 1 FROM selection_decision_traces WHERE render_job_id=j.id)
                              AND NOT EXISTS (SELECT 1 FROM idempotency_requests WHERE instr(response_json,j.id)>0)
                            ORDER BY j.completed_at,j.id LIMIT ?
                        """, (cutoff, int(policy["cleanup_batch_size"]))).fetchall()
                    elif table == "scan_runs":
                        ids = connection.execute("""
                            SELECT s.id FROM scan_runs s WHERE s.status='completed' AND s.completed_at<?
                              AND s.reconciliation_status<>'confirmation_required'
                              AND NOT EXISTS (SELECT 1 FROM photos WHERE last_seen_scan_id=s.id)
                              AND NOT EXISTS (SELECT 1 FROM scan_errors WHERE scan_id=s.id)
                              AND NOT EXISTS (SELECT 1 FROM scan_missing_candidates WHERE scan_id=s.id)
                              AND NOT EXISTS (SELECT 1 FROM job_items WHERE instr(result_json,s.id)>0)
                            ORDER BY s.completed_at,s.id LIMIT ?
                        """, (cutoff, int(policy["cleanup_batch_size"]))).fetchall()
                    elif table == "idempotency_requests":
                        # Preserve scope, fingerprint and completed response indefinitely.
                        # A replay reads only the response. Never trim a frozen pending plan.
                        ids = connection.execute("""
                            SELECT scope_key FROM idempotency_requests WHERE status='completed' AND updated_at<?
                              AND request_snapshot_json<>'{}' AND json_valid(response_json)
                              AND (reservation_expires_at IS NULL OR reservation_expires_at<?)
                            ORDER BY updated_at,scope_key LIMIT ?
                        """, (cutoff, cutoff, int(policy["cleanup_batch_size"]))).fetchall()
                    elif table == "selection_decision_candidates":
                        # 候選明細僅在其 Trace 已過保留期後才刪除。
                        ids = connection.execute(
                            "SELECT c.id FROM selection_decision_candidates c JOIN selection_decision_traces t ON t.trace_id=c.trace_id WHERE t.created_at<? ORDER BY t.created_at,c.id LIMIT ?",
                            (cutoff, int(policy["cleanup_batch_size"])),
                        ).fetchall()
                    elif table == "selection_decision_traces":
                        ids = connection.execute(
                            "SELECT id FROM selection_decision_traces t WHERE created_at<? AND release_id IS NULL "
                            "AND NOT EXISTS (SELECT 1 FROM selection_decision_candidates c WHERE c.trace_id=t.trace_id) "
                            "ORDER BY created_at,id LIMIT ?",
                            (cutoff, int(policy["cleanup_batch_size"])),
                        ).fetchall()
                    elif table == "device_content_queue_events":
                        # A terminal offline acknowledgement remains auditable until
                        # its per-item retention fence.  Non-terminal event history
                        # still follows the ordinary bounded policy.
                        ids = connection.execute(
                            """
                            SELECT e.id
                            FROM device_content_queue_events e
                            JOIN device_content_queue_items qi ON qi.id=e.queue_item_id
                            WHERE e.created_at<?
                              AND (
                                  qi.status NOT IN ('DISPLAYED','CANCELLED','EXPIRED','FAILED')
                                  OR qi.terminal_ack_retention IS NULL
                                  OR qi.terminal_ack_retention<?
                              )
                            ORDER BY e.created_at,e.id
                            LIMIT ?
                            """,
                            (cutoff, now, int(policy["cleanup_batch_size"])),
                        ).fetchall()
                    elif table == "api_usage":
                        # BudgetService and AI-limit both use the current calendar
                        # month.  A shorter operator retention value must not erase
                        # that in-window evidence before the month closes.
                        from inktime.app.repositories.settings import SettingsRepository
                        from inktime.app.services.usage_periods import usage_periods

                        periods = usage_periods(
                            str(SettingsRepository(self.database).get("general.timezone", "Asia/Taipei")),
                            now=datetime.now(timezone.utc),
                        )
                        ids = connection.execute(
                            "SELECT id FROM api_usage WHERE julianday(started_at)<julianday(?) AND julianday(started_at)<julianday(?) "
                            "AND cost_source<>'unknown' AND operation_id IS NULL AND batch_item_id IS NULL "
                            "ORDER BY started_at,id LIMIT ?",
                            (cutoff, periods["month_start"], int(policy["cleanup_batch_size"])),
                        ).fetchall()
                    else:
                        ids = connection.execute(
                            f"SELECT {id_column} FROM {table} WHERE {time_column}<? ORDER BY {time_column},{id_column} LIMIT ?",  # noqa: S608 -- mapping is fixed above
                            (cutoff, int(policy["cleanup_batch_size"])),
                        ).fetchall()
                    minimum = max(0, int(policy["minimum_items_to_keep"]))
                    if minimum and ids:
                        # Protect the newest minimum in the same writer transaction.
                        # The candidate list is already bounded by cleanup_batch_size.
                        placeholders = ",".join("?" for _ in ids)
                        if table == "selection_decision_candidates":
                            protected_sql = (
                                "SELECT id FROM (SELECT c.id FROM selection_decision_candidates c "  # noqa: S608 -- only bound placeholder count is dynamic.
                                "JOIN selection_decision_traces t ON t.trace_id=c.trace_id "
                                f"ORDER BY t.created_at DESC,c.id DESC LIMIT ?) WHERE id IN ({placeholders})"  # noqa: S608 -- bound IDs, fixed shape.
                            )
                        else:
                            protected_sql = (f"SELECT {id_column} FROM (SELECT {id_column} FROM {table} "  # noqa: S608 -- fixed internal table/column mapping.
                                             f"ORDER BY {time_column} DESC,{id_column} DESC LIMIT ?) "
                                             f"WHERE {id_column} IN ({placeholders})")  # noqa: S608 -- fixed mapping.
                        protected = connection.execute(protected_sql, (minimum, *(row[0] for row in ids))).fetchall()
                        protected_ids = {str(row[0]) for row in protected}
                        ids = [row for row in ids if str(row[0]) not in protected_ids]
                    for row in ids:
                        identifier = str(row[0])
                        connection.execute(
                            "INSERT INTO data_cleanup_items(cleanup_run_id,data_type,reference_id,action,result,created_at) VALUES (?,?,?,?,?,?)",
                            (
                                run_id,
                                policy["data_type"],
                                identifier,
                                "compact" if table == "idempotency_requests" else "delete",
                                "planned" if dry_run else "compacted" if table == "idempotency_requests" else "deleted",
                                now,
                            ),
                        )
                        if not dry_run:
                            if table == "idempotency_requests":
                                connection.execute(
                                    "UPDATE idempotency_requests SET request_snapshot_json='{}',reservation_token=NULL "
                                    "WHERE scope_key=? AND status='completed'", (identifier,)
                                )
                                continue
                            if table == "api_usage":
                                connection.execute(
                                    "INSERT INTO usage_cost_archive(job_id,photo_id,cost) "
                                    "SELECT COALESCE(job_id,''),COALESCE(photo_id,''),COALESCE(actual_cost,estimated_cost,0) "
                                    "FROM api_usage WHERE id=? "
                                    "ON CONFLICT(job_id,photo_id) DO UPDATE SET cost=cost+excluded.cost",
                                    (identifier,),
                                )
                            connection.execute(  # noqa: S608 -- mapping is fixed above
                                f"DELETE FROM {table} WHERE {id_column}=?",  # noqa: S608 -- mapping is fixed above
                                (identifier,),
                            )
                    next_summary = {**summary, policy["data_type"]: len(ids)}
                    next_outcomes = {
                        **outcomes,
                        policy["data_type"]: "planned" if dry_run else "compacted" if table == "idempotency_requests" else "deleted",
                    }
                    connection.execute(
                        "UPDATE data_retention_policies SET last_run_at=? WHERE data_type=? AND enabled=1",
                        (now, policy["data_type"]),
                    )
                    connection.execute(
                        "UPDATE data_cleanup_runs SET summary_json=? WHERE id=? AND status='running'",
                        (_json({**next_summary, "_outcomes": next_outcomes}), run_id),
                    )
                summary, outcomes = next_summary, next_outcomes
            with self.database.transaction(operation="retention_cleanup_summary") as connection:
                connection.execute(
                    "UPDATE data_cleanup_runs SET completed_at=?,status='completed',summary_json=? WHERE id=?",
                    (utc_now(), _json({**summary, "_outcomes": outcomes}), run_id),
                )
        except Exception:
            try:
                with self.database.transaction(operation="retention_cleanup_summary") as connection:
                    connection.execute(
                        "UPDATE data_cleanup_runs SET completed_at=?,status='failed',summary_json=?,error_code=? WHERE id=?",
                        (
                            utc_now(),
                            _json({**summary, "_outcomes": outcomes}),
                            "RETENTION-CLEANUP-FAILED",
                            run_id,
                        ),
                    )
            except Exception:  # noqa: S110 - preserve the original cleanup failure
                pass
            raise
        return {
            "id": run_id,
            "dry_run": dry_run,
            "summary": summary,
            "outcomes": outcomes,
        }

    def cleanup_audit_history(self) -> dict[str, int]:
        """Delete a bounded batch of terminal cleanup audits without auditing the GC itself."""

        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=CLEANUP_AUDIT_RETENTION_DAYS)
        ).isoformat()
        with self.database.transaction(operation="cleanup_audit_gc") as connection:
            deleted = connection.execute(
                """
                DELETE FROM data_cleanup_runs
                WHERE id IN (
                    SELECT id
                    FROM data_cleanup_runs
                    WHERE completed_at<?
                      AND completed_at IS NOT NULL
                      AND status IN ('completed','failed')
                    ORDER BY completed_at,id
                    LIMIT ?
                )
                """,
                (cutoff, CLEANUP_AUDIT_BATCH_SIZE),
            ).rowcount
        return {
            "deleted_runs": max(0, int(deleted)),
            "retention_days": CLEANUP_AUDIT_RETENTION_DAYS,
            "batch_size": CLEANUP_AUDIT_BATCH_SIZE,
        }

    def expire_operational_data(self) -> dict[str, int]:
        """供 Scheduler 使用的小型、冪等維護；不掃描檔案系統。"""
        now = utc_now()
        queue_gc_cutoff = (
            datetime.now(timezone.utc) - timedelta(days=90)
        ).isoformat()
        with self.database.transaction() as connection:
            feedback = connection.execute(
                "DELETE FROM photo_feedback WHERE feedback_type='SKIP_TEMPORARILY' AND expires_at IS NOT NULL AND expires_at<=?",
                (now,),
            ).rowcount
            queue = connection.execute(
                """
                UPDATE device_content_queue_items
                SET status='EXPIRED',updated_at=?
                WHERE status NOT IN ('DISPLAYED','EXPIRED','CANCELLED','FAILED')
                  AND expires_at IS NOT NULL
                  AND julianday(expires_at)<=julianday(?)
                  AND NOT (
                      status='ACKNOWLEDGED'
                      AND delivery_mode='offline_schedule'
                      AND terminal_ack_retention IS NOT NULL
                      AND julianday(terminal_ack_retention)>julianday(?)
                  )
                """,
                (now, now, now),
            ).rowcount
            queue_gc = connection.execute(
                """
                DELETE FROM device_content_queue_items
                WHERE id IN (
                    SELECT qi.id
                    FROM device_content_queue_items qi
                    WHERE qi.status IN ('DISPLAYED','CANCELLED','EXPIRED','FAILED')
                      AND qi.delivery_mode='online_queue'
                      AND qi.offline_schedule_id IS NULL
                      AND qi.updated_at<?
                      AND (qi.terminal_ack_retention IS NULL OR qi.terminal_ack_retention<?)
                      AND NOT EXISTS (
                          SELECT 1 FROM device_content_queue_events e
                          WHERE e.queue_item_id=qi.id
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM rollout_targets rt WHERE rt.queue_item_id=qi.id
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM device_content_queues q
                          WHERE q.device_id=qi.device_id
                            AND qi.release_id IN (
                                q.current_release_id,
                                q.last_known_good_release_id,
                                q.next_queued_release_id,
                                q.emergency_fallback_release_id
                            )
                      )
                    ORDER BY qi.updated_at,qi.id
                    LIMIT 200
                )
                """,
                (queue_gc_cutoff, now),
            ).rowcount
        # SQLite's lightweight planner/statistics refresh is safe here because
        # this method runs on the low-frequency operational maintenance cadence.
        try:
            with self.database.session() as connection:
                connection.execute("PRAGMA optimize")
        except Exception:  # noqa: S110
            # Maintenance statistics must never turn a committed expiry into a
            # failed scheduler step.
            pass
        return {
            "expired_feedback": int(feedback),
            "expired_queue_items": int(queue),
            "gc_queue_items": int(queue_gc),
        }

    @staticmethod
    def _rollback_identity_locked(connection, device_id: str, candidate_id: str) -> str | None:
        row = connection.execute(
            """SELECT r.id FROM device_content_queues q JOIN devices d ON d.id=q.device_id
               JOIN releases r ON r.id=q.last_known_good_release_id
               WHERE q.device_id=? AND r.id<>? AND r.render_profile=d.panel_profile
                 AND r.status IN ('published','superseded') AND r.reconciliation_status<>'payload_pruned'""",
            (device_id, candidate_id),
        ).fetchone()
        return str(row[0]) if row else None

    @staticmethod
    def _rollout_delivery_locked(connection, device_id: str, release_id: str, now: str, priority: int, deadline: str) -> str:
        connection.execute("INSERT OR IGNORE INTO device_content_queues(device_id,updated_at) VALUES (?,?)", (device_id, now))
        existing = connection.execute(
            "SELECT id,delivery_mode,status,(expires_at IS NOT NULL AND "
            "COALESCE(julianday(expires_at)<=julianday(?),1)) AS expired,"
            "(display_after IS NULL OR julianday(display_after)<=julianday(?)) AS due "
            "FROM device_content_queue_items WHERE device_id=? AND release_id=? "
            "AND status IN ('PENDING','READY','AVAILABLE','DOWNLOADED','ACKNOWLEDGED')",
            (now, now, device_id, release_id),
        ).fetchone()
        if existing:
            if existing["delivery_mode"] != "online_queue":
                raise ValueError("QUEUE-005 發布不能沿用離線時段")
            if existing["expired"] or not existing["due"] or existing["status"] == "PENDING":
                connection.execute("UPDATE device_content_queue_items SET status=?,updated_at=? WHERE id=?",
                                   ("EXPIRED" if existing["expired"] else "CANCELLED", now, existing["id"]))
            else:
                connection.execute("UPDATE device_content_queue_items SET priority=MAX(priority,?),ack_deadline=?,updated_at=? WHERE id=?",
                                   (priority, deadline, now, existing["id"]))
                connection.execute("UPDATE device_content_queues SET queue_version=queue_version+1,updated_at=? WHERE device_id=?",
                                   (now, device_id))
                return str(existing["id"])
        identifier = str(uuid4())
        position = connection.execute("SELECT COALESCE(MAX(position),0)+1 FROM device_content_queue_items WHERE device_id=?",
                                      (device_id,)).fetchone()[0]
        connection.execute(
            "INSERT INTO device_content_queue_items(id,device_id,release_id,position,priority,status,ack_deadline,created_at,updated_at) "
            "VALUES (?,?,?,?,?,'READY',?,?,?)", (identifier, device_id, release_id, position, priority, deadline, now, now),
        )
        connection.execute("UPDATE device_content_queues SET queue_version=queue_version+1,next_queued_release_id=?,updated_at=? WHERE device_id=?",
                           (release_id, now, device_id))
        return identifier

    def _start_rollback_locked(self, connection, rollout_id: str, now: str, reason: str, actor_id=None) -> None:
        campaign = connection.execute("SELECT * FROM rollout_campaigns WHERE id=?", (rollout_id,)).fetchone()
        if not campaign or campaign["status"] in {"ROLLING_BACK", "ROLLED_BACK", "COMPLETED", "FAILED", "CANCELLED"}:
            return
        connection.execute(
            "UPDATE device_content_queue_items SET status='CANCELLED',updated_at=? "
            "WHERE id IN (SELECT queue_item_id FROM rollout_targets WHERE rollout_id=?) "
            "AND status IN ('PENDING','READY','AVAILABLE','DOWNLOADED','ACKNOWLEDGED')", (now, rollout_id),
        )
        targets = connection.execute(
            "SELECT t.*,d.delivery_mode,d.panel_profile FROM rollout_targets t JOIN devices d ON d.id=t.device_id WHERE t.rollout_id=?",
            (rollout_id,),
        ).fetchall()
        missing = not targets
        for target in targets:
            device_id = str(target["device_id"])
            if str(target["delivery_mode"]) == "inktime_offline_schedule":
                connection.execute("UPDATE rollout_targets SET status='rollback_skipped_incompatible_offline',updated_at=? WHERE id=?", (now, target["id"]))
                continue
            fallback = str(target["rollback_release_id"] or "")
            valid = connection.execute(
                "SELECT 1 FROM releases WHERE id=? AND render_profile=? AND status IN ('published','superseded') "
                "AND reconciliation_status<>'payload_pruned'", (fallback, target["panel_profile"]),
            ).fetchone() if fallback else None
            if not valid:
                missing = True
                connection.execute("UPDATE rollout_targets SET status='rollback_failed',last_error_code='ROLLBACK-002',updated_at=? WHERE id=?",
                                   (now, target["id"]))
                continue
            deadline = (datetime.fromisoformat(now) + timedelta(days=1)).isoformat()
            item_id = self._rollout_delivery_locked(connection, device_id, fallback, now, 1000, deadline)
            connection.execute("UPDATE rollout_targets SET queue_item_id=?,status='rollback_pending',last_error_code=NULL,updated_at=? WHERE id=?",
                               (item_id, now, target["id"]))
        pending = connection.execute("SELECT 1 FROM rollout_targets WHERE rollout_id=? AND status='rollback_pending' LIMIT 1", (rollout_id,)).fetchone()
        no_compatible_targets = pending is None
        status = "FAILED" if no_compatible_targets else "ROLLING_BACK"
        detail = ("ROLLBACK-002 沒有可回復的線上裝置或可驗證身分" if missing or no_compatible_targets else reason)
        connection.execute("UPDATE rollout_campaigns SET status=?,rollback_reason=?,updated_at=? WHERE id=?",
                           (status, detail[:500], now, rollout_id))
        self._action(connection, rollout_id, actor_id, "rollback_failed" if missing else "rollback_started", detail)

    def _allocate_rollout_stage_locked(self, connection, campaign, stage, now: str) -> None:
        config = json.loads(str(campaign["config_json"] or "{}"))
        cohort = config.get("cohort_device_ids")
        if cohort is None:
            cohort = [str(row[0]) for row in connection.execute(
                "SELECT d.id FROM devices d JOIN releases r ON r.id=? AND r.render_profile=d.panel_profile "
                "WHERE d.enabled=1 ORDER BY d.id", (campaign["release_id"],),
            )]
            config["cohort_device_ids"] = cohort
            connection.execute("UPDATE rollout_campaigns SET config_json=? WHERE id=?", (_json(config), campaign["id"]))
        devices = connection.execute(
            "SELECT d.id,d.delivery_mode FROM devices d JOIN releases r ON r.id=? AND r.render_profile=d.panel_profile "
            "WHERE d.enabled=1 AND d.id IN (SELECT value FROM json_each(?)) ORDER BY d.id",
            (campaign["release_id"], _json(cohort)),
        ).fetchall()
        online = [row for row in devices if row["delivery_mode"] != "inktime_offline_schedule"]
        if not online:
            raise ValueError("ROLLOUT-005 沒有可用的線上 cohort；Enhanced offline 需使用 offline schedule")
        if int(stage["minimum_successful_devices"]) > len(online):
            raise ValueError("ROLLOUT-002 最少成功裝置數超過可用 cohort")
        for device in devices:
            if device["delivery_mode"] == "inktime_offline_schedule":
                inserted = connection.execute("INSERT OR IGNORE INTO rollout_targets(rollout_id,device_id,status,last_error_code,updated_at) "
                                              "VALUES (?,?,'skipped_incompatible_offline','ROLLOUT-005',?)", (campaign["id"], device["id"], now)).rowcount
                if inserted:
                    connection.execute(
                        "INSERT INTO rollout_health_events(rollout_id,device_id,event_type,severity,error_code,details_json,created_at) "
                        "VALUES (?,?,'skipped_incompatible_offline','info','ROLLOUT-005',?,?)",
                        (campaign["id"], device["id"], _json({"delivery_mode": "inktime_offline_schedule"}), now),
                    )
        count = min(len(online), max(int(stage["minimum_successful_devices"]), ceil(len(online) * int(stage["target_percent"]) / 100)))
        for device in online[:count]:
            conflict = connection.execute(
                "SELECT 1 FROM rollout_targets t JOIN rollout_campaigns c ON c.id=t.rollout_id "
                "WHERE t.device_id=? AND t.rollout_id<>? AND c.status IN ('CANARY','OBSERVING','EXPANDING','PAUSED','ROLLING_BACK') LIMIT 1",
                (device["id"], campaign["id"]),
            ).fetchone()
            if conflict:
                raise ValueError("ROLLOUT-002 裝置已有其他進行中的發布活動")
        for device in online[:count]:
            device_id = str(device["id"])
            if connection.execute("SELECT 1 FROM rollout_targets WHERE rollout_id=? AND device_id=?", (campaign["id"], device_id)).fetchone():
                continue
            fallback = self._rollback_identity_locked(connection, device_id, str(campaign["release_id"]))
            deadline = (datetime.fromisoformat(now) + timedelta(minutes=int(stage["ack_timeout_minutes"]))).isoformat()
            item_id = self._rollout_delivery_locked(connection, device_id, str(campaign["release_id"]), now, 900, deadline)
            connection.execute("INSERT INTO rollout_targets(rollout_id,device_id,status,queue_item_id,rollback_release_id,updated_at) "
                               "VALUES (?,?,'pending',?,?,?)", (campaign["id"], device_id, item_id, fallback, now))
        connection.execute("UPDATE rollout_stages SET status='active',started_at=? WHERE id=? AND status='pending'", (now, stage["id"]))

    def _evaluate_rollout_locked(self, connection, rollout_id: str, now: str, *, approved: bool = False) -> bool:
        campaign = connection.execute("SELECT * FROM rollout_campaigns WHERE id=?", (rollout_id,)).fetchone()
        if not campaign or campaign["status"] not in {"CANARY", "OBSERVING", "EXPANDING", "ROLLING_BACK"}:
            return False
        # Rotate the bounded scheduler page even when a campaign awaits ACKs.
        connection.execute("UPDATE rollout_campaigns SET updated_at=? WHERE id=?", (now, rollout_id))
        if campaign["status"] == "ROLLING_BACK":
            pending = connection.execute("SELECT 1 FROM rollout_targets WHERE rollout_id=? AND status IN ('rollback_pending','in_progress') LIMIT 1", (rollout_id,)).fetchone()
            if pending is None:
                succeeded = connection.execute(
                    "SELECT 1 FROM rollout_targets WHERE rollout_id=? AND status='succeeded' LIMIT 1",
                    (rollout_id,),
                ).fetchone()
                failed = connection.execute(
                    "SELECT 1 FROM rollout_targets WHERE rollout_id=? AND status NOT IN ('succeeded','rollback_skipped_incompatible_offline','skipped_incompatible_offline') LIMIT 1",
                    (rollout_id,),
                ).fetchone()
                status = "ROLLED_BACK" if succeeded and not failed else "FAILED"
                reason = None if status == "ROLLED_BACK" else "ROLLBACK-002 沒有可繼續回復的線上裝置"
                connection.execute("UPDATE rollout_campaigns SET status=?,rollback_reason=?,updated_at=? WHERE id=?", (status, reason, now, rollout_id))
                return True
            expired = connection.execute(
                "UPDATE rollout_targets SET status='rollback_failed',last_error_code='ROLLBACK-004',updated_at=? "
                "WHERE rollout_id=? AND status IN ('rollback_pending','in_progress') AND queue_item_id IN "
                "(SELECT id FROM device_content_queue_items WHERE julianday(ack_deadline)<=julianday(?))",
                (now, rollout_id, now),
            ).rowcount
            if expired:
                self._action(connection, rollout_id, None, "rollback_timeout", None)
                return self._evaluate_rollout_locked(connection, rollout_id, now)
            return False
        stage = connection.execute("SELECT * FROM rollout_stages WHERE rollout_id=? AND status='active' ORDER BY stage_number LIMIT 1", (rollout_id,)).fetchone()
        if not stage:
            return False
        targets = connection.execute(
            "SELECT t.status,t.last_error_code,q.status AS queue_status,q.ack_deadline FROM rollout_targets t "
            "LEFT JOIN device_content_queue_items q ON q.id=t.queue_item_id "
            "WHERE t.rollout_id=? AND t.status NOT IN ('skipped_incompatible_offline','rollback_skipped_incompatible_offline')",
            (rollout_id,),
        ).fetchall()
        total = len(targets)
        if not total:
            return False
        successes = sum(row["status"] == "succeeded" for row in targets)
        timeouts = sum(row["status"] != "succeeded" and (row["queue_status"] == "EXPIRED" or "TIMEOUT" in str(row["last_error_code"] or "")
                       or (bool(row["ack_deadline"]) and str(row["ack_deadline"]) <= now)) for row in targets)
        failures = sum(row["status"] == "failed" and "TIMEOUT" not in str(row["last_error_code"] or "") for row in targets)
        if failures / total > float(stage["maximum_failure_rate"]) or timeouts / total > float(stage["maximum_timeout_rate"]):
            self._start_rollback_locked(connection, rollout_id, now, "ROLLBACK-001 Stage 健康門檻超標")
            return False
        ready = successes >= int(stage["minimum_successful_devices"]) and successes / total >= float(stage["minimum_ack_rate"])
        if not ready:
            return False
        connection.execute("UPDATE rollout_campaigns SET status='OBSERVING',updated_at=? WHERE id=?", (now, rollout_id))
        started = datetime.fromisoformat(str(stage["started_at"]))
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        elapsed = datetime.fromisoformat(now) - started
        if elapsed < timedelta(minutes=int(stage["minimum_observation_minutes"])) or (stage["manual_approval_required"] and not approved):
            return False
        next_stage = connection.execute("SELECT * FROM rollout_stages WHERE rollout_id=? AND stage_number>? AND status='pending' ORDER BY stage_number LIMIT 1",
                                        (rollout_id, stage["stage_number"])).fetchone()
        if next_stage:
            try:
                self._allocate_rollout_stage_locked(connection, campaign, next_stage, now)
            except ValueError:
                self._start_rollback_locked(connection, rollout_id, now, "ROLLBACK-001 下一 Stage cohort 不再可用")
                return False
        connection.execute("UPDATE rollout_stages SET status='completed',completed_at=? WHERE id=?", (now, stage["id"]))
        connection.execute("UPDATE rollout_campaigns SET status=?,updated_at=? WHERE id=?", ("EXPANDING" if next_stage else "COMPLETED", now, rollout_id))
        self._action(connection, rollout_id, None, "stage_advanced" if next_stage else "completed", None)
        return True

    def evaluate_rollouts(self, *, now: datetime | None = None, limit: int = 20) -> int:
        current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
        changed = 0
        with self.database.transaction(operation="rollout_stage_evaluation") as connection:
            rows = connection.execute("SELECT id FROM rollout_campaigns WHERE status IN ('CANARY','OBSERVING','EXPANDING','ROLLING_BACK') ORDER BY updated_at,id LIMIT ?",
                                      (max(1, min(limit, 100)),)).fetchall()
            for row in rows:
                changed += int(self._evaluate_rollout_locked(connection, str(row[0]), current))
        return changed

    def _record_rollout_ack_locked(self, connection, item_id, device_id, event, payload, now):
        targets = connection.execute("SELECT t.rollout_id,c.status FROM rollout_targets t JOIN rollout_campaigns c ON c.id=t.rollout_id WHERE t.queue_item_id=?",
                                     (item_id,)).fetchall()
        for target in targets:
            rollout_id = str(target["rollout_id"])
            if target["status"] not in {"CANARY", "OBSERVING", "EXPANDING", "PAUSED", "ROLLING_BACK"}:
                continue
            status = "succeeded" if event == "DISPLAY_COMPLETED" else "failed" if event == "DISPLAY_FAILED" else "in_progress"
            connection.execute("UPDATE rollout_targets SET status=?,last_error_code=?,updated_at=? WHERE rollout_id=? AND device_id=?",
                               (status, str(payload.get("error_code") or "")[:64] or None, now, rollout_id, device_id))
            connection.execute("INSERT INTO rollout_health_events(rollout_id,device_id,event_type,severity,error_code,details_json,created_at) VALUES (?,?,?,?,?,?,?)",
                               (rollout_id, device_id, event, "error" if status == "failed" else "info", str(payload.get("error_code") or "")[:64] or None, _json({"queue_item_id": item_id}), now))
            self._evaluate_rollout_locked(connection, rollout_id, now)

    def create_rollout(
        self, *, release_id: str, name: str, user_id: str, stages: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        rollout_id, now = str(uuid4()), utc_now()
        defaults = stages or [
            {"target_percent": 1, "minimum_successful_devices": 1},
            {"target_percent": 10},
            {"target_percent": 50},
            {"target_percent": 100},
        ]
        for stage in defaults:
            if not isinstance(stage, dict):
                raise ValueError("ROLLOUT-002 每個階段必須是物件")
            for key in ("target_percent", "minimum_observation_minutes", "minimum_successful_devices", "ack_timeout_minutes"):
                if key in stage and type(stage[key]) is not int:
                    raise ValueError(f"ROLLOUT-002 {key} 必須是整數")
            if "manual_approval_required" in stage and type(stage["manual_approval_required"]) is not bool:
                raise ValueError("ROLLOUT-002 manual_approval_required 必須是布林值")
            for key, default in (("maximum_failure_rate", 0.1), ("maximum_timeout_rate", 0.1), ("minimum_ack_rate", 0.9)):
                if type(stage.get(key, default)) not in (int, float) or not 0 <= stage.get(key, default) <= 1:
                    raise ValueError("ROLLOUT-002 健康門檻必須介於 0 與 1")
        with self.database.transaction() as connection:
            if not connection.execute(
                "SELECT 1 FROM releases WHERE id=? AND status='published' AND reconciliation_status!='payload_pruned'",
                (release_id,),
            ).fetchone():
                raise ValueError("ROLLOUT-001 Release 不存在或不是已發布狀態")
            connection.execute(
                "INSERT INTO rollout_campaigns(id,release_id,name,status,created_by,created_at,updated_at) VALUES (?,?,?,'DRAFT',?,?,?)",
                (rollout_id, release_id, name[:200], user_id, now, now),
            )
            for index, stage in enumerate(defaults, 1):
                connection.execute(
                    "INSERT INTO rollout_stages(rollout_id,stage_number,target_percent,minimum_observation_minutes,minimum_successful_devices,maximum_failure_rate,maximum_timeout_rate,minimum_ack_rate,manual_approval_required,ack_timeout_minutes) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        rollout_id,
                        index,
                        max(1, min(int(stage.get("target_percent", 100)), 100)),
                        max(1, min(int(stage.get("minimum_observation_minutes", 30)), 1440)),
                        max(1, int(stage.get("minimum_successful_devices", 1))),
                        float(stage.get("maximum_failure_rate", 0.1)),
                        float(stage.get("maximum_timeout_rate", 0.1)),
                        float(stage.get("minimum_ack_rate", 0.9)),
                        int(bool(stage.get("manual_approval_required", False))),
                        max(1, min(int(stage.get("ack_timeout_minutes", 1440)), 10080)),
                    ),
                )
            self._action(connection, rollout_id, user_id, "create", None)
        return self.rollout(rollout_id) or {}

    def start_rollout(self, rollout_id: str, *, actor_id: str) -> dict[str, Any]:
        """以第一個 Stage 的小樣本建立高優先佇列，正式指派不在這裡被覆寫。"""
        now = utc_now()
        with self.database.transaction() as connection:
            campaign = connection.execute(
                "SELECT * FROM rollout_campaigns WHERE id=?", (rollout_id,)
            ).fetchone()
            if not campaign:
                raise KeyError(rollout_id)
            if str(campaign["status"]) != "DRAFT":
                raise ValueError("ROLLOUT-001 只有 DRAFT 可開始 Canary")
            stage = connection.execute(
                "SELECT * FROM rollout_stages WHERE rollout_id=? ORDER BY stage_number LIMIT 1", (rollout_id,)
            ).fetchone()
            if not stage:
                raise ValueError("ROLLOUT-001 發布活動沒有 Stage")
            self._allocate_rollout_stage_locked(connection, campaign, stage, now)
            connection.execute("UPDATE rollout_campaigns SET status='CANARY',updated_at=? WHERE id=?", (now, rollout_id))
            self._action(connection, rollout_id, actor_id, "start_canary", None)
        return self.rollout(rollout_id) or {}

    def _action(
        self, connection, rollout_id: str, actor_id: str | None, action: str, reason: str | None
    ) -> None:
        connection.execute(
            "INSERT INTO rollout_actions(rollout_id,actor_id,action,reason,created_at) VALUES (?,?,?,?,?)",
            (rollout_id, actor_id, action, reason, utc_now()),
        )

    def rollout(self, rollout_id: str) -> dict[str, Any] | None:
        with self.database.session() as connection:
            campaign = connection.execute(
                "SELECT * FROM rollout_campaigns WHERE id=?", (rollout_id,)
            ).fetchone()
            if not campaign:
                return None
            stages = connection.execute(
                "SELECT * FROM rollout_stages WHERE rollout_id=? ORDER BY stage_number", (rollout_id,)
            ).fetchall()
            targets = connection.execute(
                "SELECT * FROM rollout_targets WHERE rollout_id=? ORDER BY id", (rollout_id,)
            ).fetchall()
        return {
            "campaign": dict(campaign),
            "stages": [dict(r) for r in stages],
            "targets": [dict(r) for r in targets],
        }

    def list_rollouts(self, *, page: Any = 1, page_size: Any = 30) -> dict[str, Any]:
        number, size = self.pagination(page, page_size)
        with self.database.session() as connection:
            total = int(connection.execute("SELECT COUNT(*) FROM rollout_campaigns").fetchone()[0])
            rows = connection.execute(
                "SELECT * FROM rollout_campaigns ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (size, (number - 1) * size),
            ).fetchall()
        return {"items": [dict(r) for r in rows], "page": number, "page_size": size, "total": total}

    def transition_rollout(
        self, rollout_id: str, *, target: str, actor_id: str, reason: str | None = None
    ) -> dict[str, Any]:
        target = target.upper()
        advanced = False
        now = utc_now()
        with self.database.transaction() as connection:
            campaign = connection.execute(
                "SELECT * FROM rollout_campaigns WHERE id=?", (rollout_id,)
            ).fetchone()
            if not campaign:
                raise KeyError(rollout_id)
            current = str(campaign["status"])
            if target not in ROLL_OUT_STATES.get(current, set()):
                raise ValueError(f"ROLLOUT-001 {current} 不可轉為 {target}")
            if target == "ROLLING_BACK":
                self._start_rollback_locked(connection, rollout_id, now, reason or "人工回復", actor_id)
            elif target == "EXPANDING" and current != "PAUSED":
                advanced = self._evaluate_rollout_locked(connection, rollout_id, now, approved=True)
                if advanced:
                    self._action(connection, rollout_id, actor_id, "approve", reason)
            else:
                config = json.loads(str(campaign["config_json"] or "{}"))
                if target == "PAUSED":
                    config["pause_started_at"] = now
                elif current == "PAUSED" and config.get("pause_started_at"):
                    paused = datetime.fromisoformat(config.pop("pause_started_at"))
                    duration = max(timedelta(), datetime.fromisoformat(now) - paused)
                    stages = connection.execute("SELECT id,started_at FROM rollout_stages WHERE rollout_id=? AND status='active'", (rollout_id,)).fetchall()
                    for stage in stages:
                        started = datetime.fromisoformat(str(stage["started_at"]))
                        if started.tzinfo is None:
                            started = started.replace(tzinfo=timezone.utc)
                        connection.execute("UPDATE rollout_stages SET started_at=? WHERE id=?", ((started + duration).isoformat(), stage["id"]))
                    items = connection.execute(
                        "SELECT q.id,q.ack_deadline FROM device_content_queue_items q JOIN rollout_targets t ON t.queue_item_id=q.id "
                        "WHERE t.rollout_id=? AND q.ack_deadline IS NOT NULL AND q.status IN ('PENDING','READY','AVAILABLE','DOWNLOADED','ACKNOWLEDGED')",
                        (rollout_id,),
                    ).fetchall()
                    for item in items:
                        deadline = datetime.fromisoformat(str(item["ack_deadline"]))
                        connection.execute("UPDATE device_content_queue_items SET ack_deadline=? WHERE id=?",
                                           ((deadline + duration).isoformat(), item["id"]))
                connection.execute(
                    "UPDATE rollout_campaigns SET status=?,config_json=?,updated_at=? WHERE id=?",
                    (target, _json(config), now, rollout_id),
                )
                self._action(connection, rollout_id, actor_id, target.lower(), reason)
        if target == "EXPANDING" and current != "PAUSED" and not advanced:
            raise ValueError("ROLLOUT-002 觀察時間或健康門檻尚未通過，未擴大發布")
        result = self.rollout(rollout_id) or {}
        if target == "ROLLING_BACK" and result.get("campaign", {}).get("status") == "FAILED":
            raise ValueError("ROLLBACK-002 缺少可驗證的回復身分")
        return result
