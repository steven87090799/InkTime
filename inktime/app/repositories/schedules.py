from __future__ import annotations

from builtins import list as builtin_list
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import json
import logging
from typing import Any
from zoneinfo import ZoneInfo

from inktime.app.core.json_values import json_bool, json_int

from inktime.app.repositories.jobs import utc_now
from inktime.app.db import Database
from inktime.app.services.display_prepare import DisplayPrepareConfig


TASK_DEFAULTS: dict[str, dict[str, Any]] = {
    "incremental_scan": {
        "name": "增量掃描",
        "kind": "scan",
        "cron": "0 3 1 * *",
        "start_time": "03:00",
        "window_start": "00:00",
        "window_end": "06:00",
        "timeout_seconds": 14400,
        "retry_count": 2,
        "retry_interval_seconds": 900,
        "config": {
            "library_name": "主要照片庫",
            "root_path": "",
            "mode": "incremental",
            "build_thumbnails": True,
            "batch_size": 500,
            "concurrency": 1,
            "catch_up": True,
            "delay_high_load": True,
        },
    },
    "full_reconcile": {
        "name": "完整一致性掃描",
        "kind": "scan",
        "cron": "0 4 1 * *",
        "start_time": "04:00",
        "window_start": "00:00",
        "window_end": "08:00",
        "timeout_seconds": 28800,
        "retry_count": 1,
        "retry_interval_seconds": 1800,
        "config": {
            "library_name": "主要照片庫",
            "root_path": "",
            "mode": "full",
            "check_missing": True,
            "check_moves": True,
            "verify_hashes": False,
            "clean_orphan_thumbnails": True,
            "missing_safe_percent": 10,
            "delay_high_load": True,
        },
    },
    "display_prepare": {
        "name": "換圖準備",
        "kind": "render",
        "cron": "30 7 * * *",
        "start_time": "07:30",
        "window_start": None,
        "window_end": None,
        "timeout_seconds": 3600,
        "retry_count": 1,
        "retry_interval_seconds": 600,
        "config": {
            "lead_minutes": 30,
            "display_times": ["08:00"],
            "daily_count": 1,
            "device_ids": [],
            "candidate_years": [],
            "prefetch_count": 1,
            "ai_fallback": "use_existing",
            "render_fallback": "keep_current",
        },
    },
    "ai_schedule": {
        "name": "AI 排程入口",
        "kind": "analysis",
        "cron": "0 1 * * *",
        "start_time": "01:00",
        "window_start": "00:00",
        "window_end": "06:00",
        "timeout_seconds": 14400,
        "retry_count": 2,
        "retry_interval_seconds": 900,
        "config": {
            "mode": "disabled",
            "fixed_times": ["01:00"],
            "night_window": ["00:00", "06:00"],
            "new_photo_delay_minutes": 30,
            "strategy": "single",
            "concurrency": 1,
        },
    },
    "cache_cleanup": {
        "name": "快取清理",
        "kind": "cleanup",
        "cron": "30 4 * * *",
        "start_time": "04:30",
        "window_start": "00:00",
        "window_end": "06:00",
        "timeout_seconds": 3600,
        "retry_count": 1,
        "retry_interval_seconds": 900,
        "config": {"max_bytes": 5368709120, "retention_days": 30, "clean_orphans": True},
    },
}


class ScheduledTaskRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def ensure_defaults(self, timezone: str = "Asia/Taipei") -> None:
        now = datetime.now(ZoneInfo(timezone))
        with self.database.session() as connection:
            for key, task in TASK_DEFAULTS.items():
                next_run = self._next_run(task["cron"], now, [])
                connection.execute(
                    """
                    INSERT OR IGNORE INTO scheduled_tasks(
                        key,name,kind,cron,start_time,window_start,window_end,timeout_seconds,retry_count,
                        retry_interval_seconds,next_run,config_json,created_at,updated_at,enabled
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        key,
                        task["name"],
                        task["kind"],
                        task["cron"],
                        task["start_time"],
                        task["window_start"],
                        task["window_end"],
                        task["timeout_seconds"],
                        task["retry_count"],
                        task["retry_interval_seconds"],
                        next_run.isoformat(),
                        json.dumps({**task["config"], "_cron_semantics": "cronie_v2"}, ensure_ascii=False),
                        utc_now(),
                        utc_now(),
                        int(key not in {"display_prepare", "ai_schedule"}),
                    ),
                )

    def list(self) -> builtin_list[dict[str, Any]]:
        with self.database.session() as connection:
            rows = connection.execute("SELECT * FROM scheduled_tasks ORDER BY key").fetchall()
        return [self._row(row) for row in rows]

    def get(self, key: str, *, connection=None) -> dict[str, Any] | None:
        context = nullcontext(connection) if connection is not None else self.database.session()
        with context as active_connection:
            row = active_connection.execute("SELECT * FROM scheduled_tasks WHERE key=?", (key,)).fetchone()
        return self._row(row) if row else None

    def update(self, key: str, payload: dict[str, Any], timezone: str) -> dict[str, Any]:
        current = self.get(key)
        if current is None:
            raise KeyError(key)
        changed_cron = "cron" in payload and str(payload["cron"]).strip() != current["cron"]
        semantics = "cronie_v2" if changed_cron or payload.get("cron_semantics") == "cronie_v2" else current["cron_semantics"]
        cron = self._cron(str(payload.get("cron", current["cron"]))) if semantics == "cronie_v2" else current["cron"]
        weekdays = self._weekdays(payload.get("weekdays", current["weekdays"]))
        start_time = self._clock(str(payload.get("start_time", current["start_time"])))
        window_start = self._optional_clock(payload.get("window_start", current["window_start"]))
        window_end = self._optional_clock(payload.get("window_end", current["window_end"]))
        if (window_start is None) != (window_end is None):
            raise ValueError("時間窗起點與終點必須成對填寫或一起留空")
        enabled = json_bool(payload, "enabled", default=bool(current["enabled"]))
        config = self._config(current["kind"], current["config"], payload.get("config", {}))
        if current["kind"] == "render":
            config = dict(DisplayPrepareConfig.from_mapping(config).__dict__)
            config["display_times"] = list(config["display_times"])
            config["device_ids"] = list(config["device_ids"])
            config["candidate_years"] = list(config["candidate_years"])
        now = datetime.now(ZoneInfo(timezone))
        next_run = self._next_run(cron, now, weekdays, semantics=semantics).isoformat() if enabled else None
        preserve_cursor = bool(
            enabled and current["enabled"] and current["next_run"]
            and not changed_cron and weekdays == current["weekdays"]
            and start_time == current["start_time"] and semantics == current["cron_semantics"]
        )
        values = (
            int(enabled),
            cron,
            json.dumps(weekdays),
            start_time,
            window_start,
            window_end,
            self._bounded(payload.get("timeout_seconds", current["timeout_seconds"]), 30, 86400),
            self._bounded(payload.get("retry_count", current["retry_count"]), 0, 10),
            self._bounded(
                payload.get("retry_interval_seconds", current["retry_interval_seconds"]), 30, 86400
            ),
            current["retry_occurrence_at"] if preserve_cursor else None,
            current["next_run"] if preserve_cursor else next_run,
            json.dumps({**config, "_cron_semantics": semantics}, ensure_ascii=False),
            utc_now(), key, current["updated_at"], current["next_run"],
        )
        with self.database.session() as connection:
            updated = connection.execute(
                """UPDATE scheduled_tasks SET enabled=?,cron=?,weekdays_json=?,start_time=?,window_start=?,window_end=?,
                   timeout_seconds=?,retry_count=?,retry_interval_seconds=?,retry_occurrence_at=?,next_run=?,config_json=?,updated_at=?
                   WHERE key=? AND updated_at=? AND next_run IS ?""",
                values,
            )
            if not updated.rowcount:
                raise ValueError("排程已更新，請重新載入後再儲存")
        return self.get(key) or current

    def due(self, now: datetime) -> builtin_list[dict[str, Any]]:
        with self.database.session() as connection:
            rows = connection.execute(
                """SELECT * FROM scheduled_tasks
                   WHERE enabled=1 AND next_run IS NOT NULL
                     AND julianday(next_run)<=julianday(?)
                   ORDER BY julianday(next_run),key""",
                (now.isoformat(),),
            ).fetchall()
        tasks = []
        for row in rows:
            try:
                task = self._row(row)
                self._weekdays(task["weekdays"])
                self._cron(task["cron"])
                if task["cron_semantics"] not in {"legacy_v1", "cronie_v2"}:
                    raise ValueError("invalid cron semantics")
                tasks.append(task)
            except (ValueError, TypeError, AttributeError, RecursionError):
                logging.getLogger(__name__).error("排程格式錯誤，略過本次執行 %s", row["key"])
        return tasks

    def rebase_enabled_next_runs(
        self,
        timezone_name: str,
        *,
        now: datetime,
        connection,
    ) -> int:
        """Rebase enabled cron cursors after a live system-timezone change."""

        zone = ZoneInfo(str(timezone_name))
        authoritative = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        local_now = authoritative.astimezone(zone)
        rows = connection.execute(
            """SELECT key,cron,weekdays_json,next_run,config_json
               FROM scheduled_tasks WHERE enabled=1 ORDER BY key"""
        ).fetchall()
        updated = 0
        changed_at = utc_now()
        for row in rows:
            weekdays = json.loads(str(row["weekdays_json"] or "[]"))
            semantics = json.loads(str(row["config_json"] or "{}")).get("_cron_semantics", "legacy_v1")
            next_run = self._next_run(str(row["cron"]), local_now, weekdays, semantics=semantics).isoformat()
            if str(row["next_run"] or "") == next_run:
                continue
            connection.execute(
                "UPDATE scheduled_tasks SET retry_occurrence_at=NULL,next_run=?,updated_at=? WHERE key=?",
                (next_run, changed_at, str(row["key"])),
            )
            updated += 1
        return updated

    def mark_enqueued(self, task: dict[str, Any], now: datetime) -> None:
        next_run = self._next_run(task["cron"], now, task["weekdays"], semantics=task.get("cron_semantics", "legacy_v1")).isoformat()
        with self.database.session() as connection:
            connection.execute(
                "UPDATE scheduled_tasks SET retry_occurrence_at=NULL,next_run=?,error_status=NULL,updated_at=? "
                "WHERE key=? AND enabled=1 AND next_run IS ? AND updated_at=?",
                (next_run, utc_now(), task["key"], task["next_run"], task["updated_at"]),
            )

    def record_success(
        self,
        task: dict[str, Any],
        now: datetime,
        *,
        scheduled_occurrence_at: str,
        connection=None,
    ) -> None:
        """Record success and repair only an unadvanced scheduled cursor."""

        occurrence = datetime.fromisoformat(scheduled_occurrence_at)
        if occurrence.tzinfo is not None and now.tzinfo is not None:
            occurrence = occurrence.astimezone(now.tzinfo)
        repaired_next_run = self._next_run(task["cron"], occurrence, task["weekdays"], semantics=task.get("cron_semantics", "legacy_v1"))
        if repaired_next_run.tzinfo is not None and now.tzinfo is not None:
            repair_is_due = repaired_next_run.astimezone(timezone.utc) <= now.astimezone(
                timezone.utc
            )
        else:
            repair_is_due = repaired_next_run <= now
        if repair_is_due:
            repaired_next_run = self._next_run(task["cron"], now, task["weekdays"], semantics=task.get("cron_semantics", "legacy_v1"))
        repaired_next_run_iso = repaired_next_run.isoformat()
        completed_at = utc_now()
        context = nullcontext(connection) if connection is not None else self.database.session()
        with context as active_connection:
            active_connection.execute(
                """UPDATE scheduled_tasks
                   SET last_success=?,error_status=NULL,
                       next_run=CASE WHEN next_run=? THEN ? ELSE next_run END,
                       updated_at=?
                   WHERE key=?""",
                (
                    completed_at,
                    scheduled_occurrence_at,
                    repaired_next_run_iso,
                    completed_at,
                    task["key"],
                ),
            )

    def record_terminal_outcome(
        self, task: dict[str, Any], _outcome_code: str, now: datetime, *, connection=None
    ) -> None:
        """Advance a successful business outcome without recording a failure."""

        next_run = self._next_run(task["cron"], now, task["weekdays"], semantics=task.get("cron_semantics", "legacy_v1")).isoformat()
        context = nullcontext(connection) if connection is not None else self.database.session()
        with context as active_connection:
            active_connection.execute(
                """UPDATE scheduled_tasks
                   SET last_failure=NULL,error_status=NULL,retry_occurrence_at=NULL,next_run=?,updated_at=?
                   WHERE key=?""",
                (next_run, utc_now(), task["key"]),
            )

    def record_retry_exhausted(
        self, task: dict[str, Any], message: str, now: datetime, *, connection=None
    ) -> None:
        """Record an exhausted Job budget while preserving the normal cron cursor."""

        next_run = self._next_run(task["cron"], now, task["weekdays"], semantics=task.get("cron_semantics", "legacy_v1")).isoformat()
        context = nullcontext(connection) if connection is not None else self.database.session()
        with context as active_connection:
            active_connection.execute(
                "UPDATE scheduled_tasks SET last_failure=?,error_status=?,retry_occurrence_at=NULL,next_run=?,updated_at=? WHERE key=?",
                (utc_now(), message[:1000], next_run, utc_now(), task["key"]),
            )

    def record_failure(self, task: dict[str, Any], message: str, now: datetime) -> None:
        retry_at = now + timedelta(seconds=int(task["retry_interval_seconds"]))
        with self.database.session() as connection:
            connection.execute(
                "UPDATE scheduled_tasks SET last_failure=?,error_status=?,retry_occurrence_at=COALESCE(retry_occurrence_at,next_run),"
                "next_run=?,updated_at=? WHERE key=? AND enabled=1 AND next_run IS ? AND updated_at=?",
                (utc_now(), message[:1000], retry_at.isoformat(), utc_now(), task["key"],
                 task["next_run"], task["updated_at"]),
            )

    def record_terminal(
        self, task: dict[str, Any], message: str, now: datetime, *, connection=None
    ) -> None:
        """Record a deterministic stop while advancing to the next normal cron slot.

        A missing-content/configuration result is useful operator context, but
        it is not a reason to wake the scheduler again after the short retry
        interval.  Keep the error visible and let the normal schedule decide
        when the task is next eligible.
        """

        next_run = self._next_run(task["cron"], now, task["weekdays"], semantics=task.get("cron_semantics", "legacy_v1")).isoformat()
        context = nullcontext(connection) if connection is not None else self.database.session()
        with context as active_connection:
            active_connection.execute(
                "UPDATE scheduled_tasks SET last_failure=?,error_status=?,retry_occurrence_at=NULL,next_run=?,updated_at=? WHERE key=?",
                (utc_now(), message[:1000], next_run, utc_now(), task["key"]),
            )

    @staticmethod
    def _row(row) -> dict[str, Any]:
        result = dict(row)
        result["enabled"] = bool(result["enabled"])
        result["weekdays"] = json.loads(result.pop("weekdays_json"))
        result["config"] = json.loads(result.pop("config_json"))
        result["cron_semantics"] = result["config"].pop("_cron_semantics", "legacy_v1")
        return result

    @staticmethod
    def _bounded(value: Any, lower: int, upper: int) -> int:
        if type(value) is not int:
            raise ValueError("排程數值必須是 JSON 整數")
        if not lower <= value <= upper:
            raise ValueError(f"排程數值必須介於 {lower}–{upper}")
        return value

    @staticmethod
    def _clock(value: str) -> str:
        if len(value) != 5 or value[2] != ":":
            raise ValueError("時間必須是 HH:MM")
        hour, minute = value.split(":")
        if (
            not hour.isdigit()
            or not minute.isdigit()
            or not 0 <= int(hour) <= 23
            or not 0 <= int(minute) <= 59
        ):
            raise ValueError("時間必須是 HH:MM")
        return f"{int(hour):02d}:{int(minute):02d}"

    def _optional_clock(self, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("時間必須是 HH:MM 字串或 null")
        return None if value == "" else self._clock(value)

    @staticmethod
    def _weekdays(value: Any) -> builtin_list[int]:
        if not isinstance(value, list) or any(type(day) is not int or day < 0 or day > 6 for day in value):
            raise ValueError("星期必須是 0 到 6 的陣列")
        return sorted(set(value))

    @staticmethod
    def _config(kind: str, current: dict[str, Any], updates: Any) -> dict[str, Any]:
        if type(updates) is not dict:
            raise ValueError("排程 config 必須是 JSON 物件")
        integer_fields: dict[str, tuple[int, int]] = {
            "batch_size": (1, 100_000),
            "concurrency": (1, 32),
            "missing_safe_percent": (0, 100),
            "lead_minutes": (0, 1440),
            "daily_count": (1, 24),
            "prefetch_count": (1, 10),
            "new_photo_delay_minutes": (0, 43_200),
            "max_bytes": (1, 10 * 1024 * 1024 * 1024 * 1024),
            "retention_days": (0, 3650),
        }
        boolean_fields = {
            "build_thumbnails",
            "catch_up",
            "delay_high_load",
            "check_missing",
            "check_moves",
            "verify_hashes",
            "clean_orphan_thumbnails",
            "clean_orphans",
        }
        allowed_by_kind = {
            "scan": {
                "library_name",
                "root_path",
                "mode",
                "batch_size",
                "concurrency",
                "catch_up",
                "delay_high_load",
                "build_thumbnails",
                "check_missing",
                "check_moves",
                "verify_hashes",
                "clean_orphan_thumbnails",
                "missing_safe_percent",
            },
            "render": set(DisplayPrepareConfig.ALLOWED_KEYS),
            "analysis": {
                "mode",
                "fixed_times",
                "night_window",
                "new_photo_delay_minutes",
                "strategy",
                "concurrency",
            },
            "cleanup": {"max_bytes", "retention_days", "clean_orphans"},
        }
        allowed = allowed_by_kind.get(kind)
        if allowed is None:
            raise ValueError("不支援的排程 kind")
        unknown = sorted(set(updates) - allowed)
        if unknown:
            raise ValueError(f"排程 config 不支援欄位：{', '.join(unknown)}")
        if kind == "analysis" and any(key in updates and updates[key] != current.get(key)
                                      for key in ("fixed_times", "night_window")):
            raise ValueError("請用頂層 Cron 與執行時窗調整排程，舊時間欄位僅供讀取")
        validated = dict(updates)
        for field in set(updates) & set(integer_fields):
            lower, upper = integer_fields[field]
            validated[field] = json_int(
                updates,
                field,
                minimum=lower,
                maximum=upper,
                error_prefix="SCHEDULE-002",
            )
        for field in set(updates) & boolean_fields:
            validated[field] = json_bool(updates, field, error_prefix="SCHEDULE-002")
        merged = current | validated
        if kind == "render":
            normalized = DisplayPrepareConfig.from_mapping(merged)
            result = dict(normalized.__dict__)
            result["display_times"] = list(result["display_times"])
            result["device_ids"] = list(result["device_ids"])
            result["candidate_years"] = list(result["candidate_years"])
            return result
        return merged

    @staticmethod
    def _cron(value: str) -> str:
        fields = value.split()
        if len(fields) != 5 or len(value) > 256:
            raise ValueError("Cron 必須是五欄格式")
        for field, bounds in zip(fields, ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7)), strict=True):
            ScheduledTaskRepository._field_values(field, *bounds)
        return " ".join(fields)

    @staticmethod
    def _field_values(field: str, lower: int, upper: int) -> set[int]:
        values: set[int] = set()
        for part in field.split(","):
            if part == "*":
                values.update(range(lower, upper + 1))
            elif part.startswith("*/") and part[2:].isdigit() and int(part[2:]) > 0:
                values.update(range(lower, upper + 1, int(part[2:])))
            elif part.isdigit() and lower <= int(part) <= upper:
                values.add(int(part))
            else:
                raise ValueError("Cron 僅支援範圍內數字、*、逗號與正數 */間隔")
        return values

    @staticmethod
    def _matches(field: str, value: int) -> bool:
        for part in field.split(","):
            if part == "*" or part == str(value):
                return True
            if part.startswith("*/") and int(part[2:]) > 0 and value % int(part[2:]) == 0:
                return True
        return False

    def _next_run(self, cron: str, after: datetime, weekdays: builtin_list[int], *, semantics: str = "cronie_v2") -> datetime:
        minute, hour, day, month, weekday = cron.split()
        if semantics not in {"legacy_v1", "cronie_v2"}:
            raise ValueError("不支援的 Cron 語義版本")
        fields = None
        if semantics == "cronie_v2":
            self._cron(cron)
            fields = [self._field_values(field, *bounds) for field, bounds in
                      zip((minute, hour, day, month, weekday), ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7)), strict=True)]
            if 7 in fields[4]:
                fields[4].add(0)
        # A Gregorian calendar repeats every 400 years. Reject impossible
        # dates without visiting every minute in that cycle.
        hours = sorted(fields[1]) if fields else [v for v in range(24) if self._matches(hour, v)]
        minutes = sorted(fields[0]) if fields else [v for v in range(60) if self._matches(minute, v)]
        wall = after.replace(tzinfo=None, second=0, microsecond=0)
        for offset in range(min(146097, (datetime.max.date()-wall.date()).days) + 1):
            date = wall + timedelta(days=offset)
            if weekdays and date.weekday() not in weekdays:
                continue
            dow = (date.weekday()+1) % 7
            if fields:
                dom_ok, dow_ok = date.day in fields[2], dow in fields[4]
                match = (dom_ok and dow_ok) if "*" in day or "*" in weekday else (dom_ok or dow_ok)
                if date.month not in fields[3] or not match:
                    continue
            elif not (self._matches(day, date.day) and self._matches(month, date.month)
                      and self._matches(weekday, dow)):
                continue
            zone = after.tzinfo
            for h in hours:
                for m in minutes:
                    local = date.replace(hour=h, minute=m)
                    # Never replay a wall minute already reached. For a future
                    # wall minute in a repeated hour, the first occurrence may
                    # already be past, so consider both absolute instants.
                    if local <= wall:
                        continue
                    if zone is None:
                        return local
                    for fold in (0, 1):
                        instant = local.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
                        if instant <= after.astimezone(timezone.utc):
                            continue
                        candidate = instant.astimezone(zone)
                        if candidate.replace(tzinfo=None) == local:
                            return candidate
        raise ValueError("Cron 在完整曆法週期內沒有可執行時間")
