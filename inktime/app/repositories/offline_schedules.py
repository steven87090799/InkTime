"""Atomic server-side preparation and device projection for offline schedules."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from dataclasses import dataclass
from contextlib import nullcontext
from pathlib import Path
import hashlib
import json
import re
from typing import Any, Mapping, Sequence
from urllib.parse import quote
from uuid import uuid4
from zoneinfo import ZoneInfo

from inktime.app.core.paths import UnsafePathError
from inktime.app.db import Database
from inktime.app.domain.photopainter.offline_schedule import (
    MAX_OFFLINE_SLOTS,
    MINIMUM_SCHEDULE_GAP_MINUTES,
    OFFLINE_PREPARE_BOOTSTRAP_AT,
    normalize_sync_strategy,
    local_slot_datetime,
    resolved_slot_datetimes,
    offline_prepare_plan,
    offline_schedule_capability_is_usable,
    resolve_offline_schedule_max_slots,
    slot_deadlines,
    validate_offline_schedule,
)
from inktime.app.services.device_releases import payload_entry_from_manifest


_RELEASE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MAX_PREPARED_SLOTS = MAX_OFFLINE_SLOTS
TERMINAL_PREPARATION_OUTCOMES = frozenset({"NO_CONTENT", "NO_ELIGIBLE_CANDIDATES"})
RECOVERABLE_SHORTAGE_CODES = frozenset({"NO_CONTENT", "NO_ELIGIBLE_CANDIDATES"})
SHORTAGE_RETRY_COOLDOWN_SECONDS = 3600
TRANSIENT_RETRY_BASE_SECONDS = 1800
TRANSIENT_RETRY_CAP_SECONDS = 14_400


@dataclass(frozen=True)
class RetryAfterDetails:
    retry_after_epoch: int
    next_slot_epoch: int | None


class OfflineScheduleRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def times_for_date(self, target: date, fallback) -> list[str]:
        from inktime.app.domain.photopainter.weekly_schedule import weekly_times
        from inktime.app.repositories.settings import SettingsRepository
        return weekly_times(SettingsRepository(self.database), target, fallback)

    @staticmethod
    def playlist_version(
        *,
        device_id: str,
        target_date: str,
        config_version: int,
        schedule_times: Sequence[str],
        release_ids: Sequence[str],
    ) -> str:
        """Return the immutable identity of one prepared device-day playlist."""

        material = {
            "device_id": str(device_id),
            "target_date": str(target_date),
            "config_version": int(config_version),
            "schedule_times": [str(value) for value in schedule_times],
            "release_ids": [str(value) for value in release_ids],
        }
        encoded = json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    @staticmethod
    def _date(value: str) -> date:
        try:
            return date.fromisoformat(str(value))
        except ValueError as exc:
            raise ValueError("DEVICE-008 target_date 必須是 YYYY-MM-DD") from exc

    @staticmethod
    def _show_at(target_date: date, slot: str, timezone_name: str) -> str:
        local = local_slot_datetime(target_date, slot, timezone_name)
        return local.astimezone(timezone.utc).isoformat()

    @staticmethod
    def next_prepare_deadline(
        *,
        now: datetime,
        timezone_name: str,
        schedule_times: Sequence[str],
        prefetch_lead_minutes: int,
        server_margin_minutes: int,
        future_prepare_hour_local: int,
        sync_strategy: str = "first_display_lead",
        sync_time: str | None = None,
        minimum_gap_minutes: int = MINIMUM_SCHEDULE_GAP_MINUTES,
        maximum_slots: int = MAX_PREPARED_SLOTS,
        skip_target_dates: Sequence[str] = (),
        dated_schedule_times: Mapping[str, Sequence[str]] | None = None,
    ) -> str:
        """Return the canonical domain policy's next persisted deadline."""

        return offline_prepare_plan(
            now=now,
            timezone_name=timezone_name,
            schedule_times=schedule_times,
            prefetch_lead_minutes=prefetch_lead_minutes,
            server_margin_minutes=server_margin_minutes,
            future_prepare_hour_local=future_prepare_hour_local,
            sync_strategy=sync_strategy,
            sync_time=sync_time,
            minimum_gap_minutes=minimum_gap_minutes,
            maximum_slots=maximum_slots,
            skip_target_dates=skip_target_dates,
            dated_schedule_times=dated_schedule_times,
        ).next_deadline.isoformat()

    @staticmethod
    def retry_after_epoch(
        *,
        now: datetime,
        timezone_name: str,
        schedule_times: Sequence[str],
        prefetch_lead_minutes: int,
        server_margin_minutes: int,
        sync_strategy: str = "first_display_lead",
        sync_time: str | None = None,
        minimum_gap_minutes: int = MINIMUM_SCHEDULE_GAP_MINUTES,
        maximum_slots: int = MAX_PREPARED_SLOTS,
    ) -> int:
        """Return the retry epoch while retaining the legacy scalar API."""

        return OfflineScheduleRepository.retry_after_details(
            now=now,
            timezone_name=timezone_name,
            schedule_times=schedule_times,
            prefetch_lead_minutes=prefetch_lead_minutes,
            server_margin_minutes=server_margin_minutes,
            sync_strategy=sync_strategy,
            sync_time=sync_time,
            minimum_gap_minutes=minimum_gap_minutes,
            maximum_slots=maximum_slots,
        ).retry_after_epoch

    @staticmethod
    def retry_after_details(
        *,
        now: datetime,
        timezone_name: str,
        schedule_times: Sequence[str],
        prefetch_lead_minutes: int,
        server_margin_minutes: int,
        sync_strategy: str = "first_display_lead",
        sync_time: str | None = None,
        minimum_gap_minutes: int = MINIMUM_SCHEDULE_GAP_MINUTES,
        maximum_slots: int = MAX_PREPARED_SLOTS,
        tomorrow_schedule_times: Sequence[str] | None = None,
    ) -> RetryAfterDetails:
        """Choose a bounded retry without skipping a remaining local slot."""

        if not 0 <= int(prefetch_lead_minutes) <= 120:
            raise ValueError("DEVICE-008 prefetch_lead_minutes 不合法")
        if not 0 <= int(server_margin_minutes) <= 60:
            raise ValueError("DEVICE-008 server_prefetch_margin_minutes 不合法")
        try:
            zone = ZoneInfo(str(timezone_name))
        except (TypeError, ValueError) as exc:
            raise ValueError("DEVICE-008 裝置 IANA 時區不合法") from exc
        local_now = now
        if local_now.tzinfo is None:
            local_now = local_now.replace(tzinfo=timezone.utc)
        local_now = local_now.astimezone(zone)
        strategy, normalized_sync_time = normalize_sync_strategy(sync_strategy, sync_time)
        slots = validate_offline_schedule(
            schedule_times,
            maximum=resolve_offline_schedule_max_slots(
                {"offline_schedule_max_slots": maximum_slots}
            ),
            minimum_gap_minutes=minimum_gap_minutes,
        )
        lead = int(prefetch_lead_minutes)
        margin = int(server_margin_minutes)

        def day_epochs(target: date, values: list[str]) -> list[int]:
            return [epoch(value) for value in resolved_slot_datetimes(
                target, values, zone, minimum_gap_minutes=minimum_gap_minutes, maximum_slots=maximum_slots
            )]

        def epoch(value: datetime) -> int:
            return int(value.astimezone(timezone.utc).timestamp())

        def retry_before_slots(slot_epochs: list[int]) -> RetryAfterDetails | None:
            for slot_epoch in slot_epochs:
                # Integer epochs deliberately leave a one-second guard.  A
                # sub-second "almost due" Slot is not a valid retry target;
                # continue to the next serviceable Slot instead.
                if slot_epoch <= now_epoch + 1:
                    continue
                safe_deadline = slot_epoch - min(lead, 5) * 60
                candidate = min(now_epoch + 15 * 60, safe_deadline)
                candidate = max(candidate, now_epoch + 60)
                if candidate >= slot_epoch:
                    candidate = slot_epoch - 1
                if now_epoch < candidate < slot_epoch:
                    return RetryAfterDetails(candidate, slot_epoch)
            return None

        def retry_for_day(target: date, *, allow_prepare_point: bool) -> RetryAfterDetails | None:
            slot_epochs = day_epochs(target, slots)
            if allow_prepare_point:
                if strategy == "fixed_daily":
                    assert normalized_sync_time is not None
                    prepare_epoch = epoch(local_slot_datetime(target, normalized_sync_time, zone))
                else:
                    prepare_epoch = slot_epochs[0] - (lead + margin) * 60
                if now_epoch < prepare_epoch < slot_epochs[0]:
                    return RetryAfterDetails(prepare_epoch, slot_epochs[0])
            return retry_before_slots(slot_epochs)

        today = local_now.date()
        now_epoch = epoch(local_now)

        # Rule A/B: stay on today while its first prepare point is due and a
        # serviceable future Slot remains.  The helper uses only integer
        # epochs, so an imminent first Slot cannot fall into a generic retry.
        today_details = retry_for_day(today, allow_prepare_point=True)
        if today_details is not None:
            return today_details

        # Rule C: only after today's serviceable Slots are exhausted may the
        # retry move to tomorrow's first prepare point.  Preserve the legacy
        # null next_slot_epoch for this normal cross-day transition.
        tomorrow = today + timedelta(days=1)
        tomorrow_times = slots if tomorrow_schedule_times is None else validate_offline_schedule(
            tomorrow_schedule_times,
            maximum=resolve_offline_schedule_max_slots({"offline_schedule_max_slots": maximum_slots}),
            minimum_gap_minutes=minimum_gap_minutes,
        )
        tomorrow_slots = day_epochs(tomorrow, tomorrow_times)
        if strategy == "fixed_daily":
            assert normalized_sync_time is not None
            tomorrow_prepare = epoch(local_slot_datetime(tomorrow, normalized_sync_time, zone))
        else:
            tomorrow_prepare = tomorrow_slots[0] - (lead + margin) * 60
        if now_epoch < tomorrow_prepare < tomorrow_slots[0]:
            return RetryAfterDetails(tomorrow_prepare, None)
        tomorrow_details = retry_before_slots(tomorrow_slots)
        if tomorrow_details is not None:
            return tomorrow_details
        # There is no representable integer strictly before an imminent
        # boundary Slot.  Keep recovery bounded at the next integer rather
        # than turning a normal time boundary into a generic API fallback.
        return RetryAfterDetails(now_epoch + 1, None)

    @staticmethod
    def retry_after_target_details(
        *,
        now: datetime,
        timezone_name: str,
        target_date: str,
        schedule_times: Sequence[str],
        prefetch_lead_minutes: int,
        server_margin_minutes: int,
        sync_strategy: str = "first_display_lead",
        sync_time: str | None = None,
        minimum_gap_minutes: int = MINIMUM_SCHEDULE_GAP_MINUTES,
        maximum_slots: int = MAX_PREPARED_SLOTS,
    ) -> RetryAfterDetails:
        """Return a bounded retry for the explicitly bounded next target day."""

        target = OfflineScheduleRepository._date(target_date)
        if not 0 <= int(prefetch_lead_minutes) <= 120:
            raise ValueError("DEVICE-008 prefetch_lead_minutes 不合法")
        if not 0 <= int(server_margin_minutes) <= 60:
            raise ValueError("DEVICE-008 server_prefetch_margin_minutes 不合法")
        try:
            zone = ZoneInfo(str(timezone_name))
        except (TypeError, ValueError) as exc:
            raise ValueError("DEVICE-008 裝置 IANA 時區不合法") from exc
        local_now = now
        if local_now.tzinfo is None:
            local_now = local_now.replace(tzinfo=timezone.utc)
        local_now = local_now.astimezone(zone)
        strategy, normalized_sync_time = normalize_sync_strategy(sync_strategy, sync_time)
        slots = validate_offline_schedule(
            schedule_times,
            maximum=resolve_offline_schedule_max_slots(
                {"offline_schedule_max_slots": maximum_slots}
            ),
            minimum_gap_minutes=minimum_gap_minutes,
        )
        lead = int(prefetch_lead_minutes)
        margin = int(server_margin_minutes)
        now_epoch = int(local_now.astimezone(timezone.utc).timestamp())

        epochs = [int(value.timestamp()) for value in resolved_slot_datetimes(
            target, slots, zone, minimum_gap_minutes=minimum_gap_minutes, maximum_slots=maximum_slots
        )]
        if strategy == "fixed_daily":
            assert normalized_sync_time is not None
            prepare_epoch = int(
                local_slot_datetime(target, normalized_sync_time, zone)
                .astimezone(timezone.utc)
                .timestamp()
            )
        else:
            prepare_epoch = epochs[0] - (lead + margin) * 60
        if now_epoch < prepare_epoch < epochs[0]:
            return RetryAfterDetails(prepare_epoch, epochs[0])
        for candidate_slot in epochs:
            if candidate_slot <= now_epoch + 1:
                continue
            safe_deadline = candidate_slot - min(lead, 5) * 60
            retry_epoch = min(now_epoch + 15 * 60, safe_deadline)
            retry_epoch = max(retry_epoch, now_epoch + 60)
            if retry_epoch >= candidate_slot:
                retry_epoch = candidate_slot - 1
            if now_epoch < retry_epoch < candidate_slot:
                return RetryAfterDetails(retry_epoch, candidate_slot)
        # At the integer boundary there may be no representable epoch strictly
        # before the first Slot.  Return the next integer wake without a
        # generic 15-minute exception path; callers keep next_slot nullable.
        return RetryAfterDetails(now_epoch + 1, None)

    @staticmethod
    def _manifest_entry(manifest_json: str) -> dict[str, Any]:
        try:
            manifest = json.loads(manifest_json)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ValueError("QUEUE-002 Release Manifest 不可解析") from exc
        try:
            return payload_entry_from_manifest(manifest)
        except (ValueError, UnsafePathError) as exc:
            raise ValueError("QUEUE-002 Release Payload 不符合完整性契約") from exc

    def _row(self, connection, schedule_id: str) -> dict[str, Any] | None:
        schedule = connection.execute(
            "SELECT * FROM device_offline_schedules WHERE id=?", (schedule_id,)
        ).fetchone()
        if schedule is None:
            return None
        slots = connection.execute(
            """
            SELECT s.id AS slot_id,s.slot_index,s.show_at,s.release_id,s.queue_item_id,s.sha256,
                   r.width,r.height,r.pixel_format,r.render_profile,r.manifest_json,
                   q.queue_version,qi.offline_prefetch_allowed,qi.offline_schedule_id,
                   qi.ack_deadline,qi.terminal_ack_retention
            FROM device_offline_schedule_slots s
            JOIN releases r ON r.id=s.release_id
            JOIN device_content_queue_items qi ON qi.id=s.queue_item_id
            LEFT JOIN device_content_queues q ON q.device_id=qi.device_id
            WHERE schedule_id=? ORDER BY slot_index
            """,
            (schedule_id,),
        ).fetchall()
        normalized_slots: list[dict[str, Any]] = []
        for raw_slot in slots:
            slot = dict(raw_slot)
            try:
                manifest = json.loads(str(slot.pop("manifest_json") or "{}"))
                entry = self._manifest_entry(json.dumps(manifest, ensure_ascii=False))
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise ValueError("QUEUE-002 Release Manifest 不符合離線排程契約") from exc
            filename = str(entry["name"])
            try:
                show_at_epoch = int(datetime.fromisoformat(str(slot["show_at"])).timestamp())
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("QUEUE-002 離線排程 show_at 時間格式不合法") from exc
            slot.update(
                {
                    "sha256": str(entry["sha256"]).lower(),
                    "source_photo_id": str(entry.get("source_photo_id") or "") or None,
                    "show_at_epoch": show_at_epoch,
                    "size": int(entry["size"]),
                    "width": int(slot["width"]),
                    "height": int(slot["height"]),
                    "pixel_format": str(slot["pixel_format"]),
                    "render_profile": str(slot["render_profile"]),
                    "queue_version": int(slot["queue_version"] or 0),
                    "offline_prefetch_allowed": bool(slot["offline_prefetch_allowed"]),
                    "download_url": (
                        f"/api/device/v1/queue/items/{quote(str(slot['queue_item_id']), safe='')}/files/"
                        f"{quote(filename, safe='')}"
                    ),
                }
            )
            normalized_slots.append(slot)
        try:
            snapshot_json = json.loads(str(schedule["snapshot_json"] or "{}"))
        except (TypeError, ValueError, json.JSONDecodeError):
            snapshot_json = {}
        playlist_version = snapshot_json.get("playlist_version") if isinstance(snapshot_json, dict) else None
        if not isinstance(playlist_version, str) or not re.fullmatch(r"[0-9a-f]{64}", playlist_version):
            playlist_version = ""
            try:
                schedule_times = json.loads(str(schedule["schedule_times_json"] or "[]"))
            except (TypeError, ValueError, json.JSONDecodeError):
                schedule_times = []
            release_ids = [str(slot["release_id"]) for slot in normalized_slots]
            if (isinstance(schedule_times, list) and len(schedule_times) == len(release_ids)
                    and release_ids and all(slot["release_id"] and slot["slot_index"] == index
                                            for index, slot in enumerate(normalized_slots))
                    and all(isinstance(clock, str) and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", clock)
                            for clock in schedule_times)):
                playlist_version = self.playlist_version(
                    device_id=str(schedule["device_id"]),
                    target_date=str(schedule["target_date"]),
                    config_version=int(schedule["config_version"]),
                    schedule_times=schedule_times,
                    release_ids=release_ids,
                )
            elif schedule["status"] == "ready":
                raise ValueError("QUEUE-005 無法重建離線清單版本，快照或時段不完整")
        device_snapshot = {
            "id": str(schedule["device_id"]),
            "panel_profile": str(schedule["panel_profile"]),
            "rotation": int(schedule["rotation"]),
            "timezone": str(schedule["timezone"]),
            "schedule_times_json": str(schedule["schedule_times_json"]),
            "prefetch_lead_minutes": int(schedule["prefetch_lead_minutes"]),
            "button_wake_action": str(schedule["button_wake_action"]),
            "offline_schedule_version": int(schedule["offline_schedule_version"]),
            "minimum_schedule_gap_minutes": int(
                schedule["minimum_schedule_gap_minutes"] or MINIMUM_SCHEDULE_GAP_MINUTES
            ),
            "sync_strategy": str(schedule["sync_strategy"] or "first_display_lead"),
            "sync_time": schedule["sync_time"],
            "snapshot_json": snapshot_json if isinstance(snapshot_json, dict) else {},
        }
        return {
            "schedule": dict(schedule),
            "device": device_snapshot,
            "playlist_version": playlist_version,
            "slots": normalized_slots,
        }

    @staticmethod
    def _snapshot_dict(raw: object) -> dict[str, Any]:
        try:
            snapshot = json.loads(str(raw or "{}"))
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}
        return snapshot if isinstance(snapshot, dict) else {}

    def download_summary(self, device_id: str, *, target_date: str, config_version: int) -> dict[str, Any]:
        """Verified downloads for the current day's current configuration only."""
        with self.database.session() as connection:
            rows = connection.execute(
                """
                SELECT slot.release_id,
                       (SELECT MAX(event.created_at) FROM device_content_queue_events event
                        WHERE event.queue_item_id=slot.queue_item_id
                          AND event.event_type='HASH_VERIFIED') AS verified_at
                FROM device_offline_schedules schedule
                JOIN device_offline_schedule_slots slot ON slot.schedule_id=schedule.id
                WHERE schedule.device_id=? AND schedule.target_date=?
                  AND schedule.config_version=? AND schedule.status='ready'
                ORDER BY slot.slot_index
                """,
                (device_id, target_date, config_version),
            ).fetchall()
        verified = [row for row in rows if row["verified_at"]]
        last = max(verified, key=lambda row: str(row["verified_at"])) if verified else None
        return {
            "target_date": target_date, "config_version": config_version,
            "total": len(rows), "verified": len(verified),
            "last_release_id": str(last["release_id"]) if last else None,
            "last_verified_at": str(last["verified_at"]) if last else None,
        }

    def latest_for_device(self, device_id: str) -> dict[str, Any] | None:
        with self.database.session() as connection:
            row = connection.execute(
                """
                SELECT device_offline_schedules.id AS id FROM device_offline_schedules
                WHERE device_id=? AND status='ready'
                ORDER BY target_date DESC,config_version DESC,created_at DESC
                LIMIT 1
                """,
                (device_id,),
            ).fetchone()
            return self._row(connection, str(row["id"])) if row else None

    def terminal_outcome_for_device(
        self,
        *,
        device_id: str,
        target_date: str,
        config_version: int,
    ) -> dict[str, Any] | None:
        """Return a terminal no-content result for one exact device-day config."""

        with self.database.session() as connection:
            row = connection.execute(
                """
                SELECT id,status,terminal_outcome_code,updated_at
                FROM device_offline_schedules
                WHERE device_id=?
                  AND target_date=?
                  AND config_version=?
                  AND status='failed'
                  AND terminal_outcome_code IN ('NO_CONTENT','NO_ELIGIBLE_CANDIDATES')
                ORDER BY updated_at DESC,id DESC LIMIT 1
                """,
                (device_id, self._date(target_date).isoformat(), int(config_version)),
            ).fetchone()
        return dict(row) if row else None

    def content_notice_for_device(
        self, *, device_id: str, target_date: str, config_version: int,
    ) -> dict[str, Any] | None:
        """Explain a completed shortage, never a pending prepare or transport error.

        Existence probes avoid loading a large NAS library into memory. An empty
        library needs a successful full census for every enabled root; unscanned,
        inaccessible or partially scanned libraries only get the generic notice.
        None of these outcomes means that every photo has already been displayed.
        """
        if self.terminal_outcome_for_device(
            device_id=device_id, target_date=target_date, config_version=config_version,
        ) is None:
            return None
        with self.database.session() as connection:
            display_setting = connection.execute(
                "SELECT value_json FROM settings WHERE key='render.content_mode'"
            ).fetchone()
            photo_only = display_setting is not None and display_setting[0] == '"photo_only"'
            has_photos = connection.execute(
                "SELECT 1 FROM photos p JOIN libraries l ON l.id=p.library_id "
                "WHERE l.enabled=1 AND p.lifecycle_status='active' LIMIT 1"
            ).fetchone() is not None
            has_analysis = connection.execute(
                "SELECT 1 FROM photo_analysis a JOIN photos p ON p.id=a.photo_id "
                "JOIN libraries l ON l.id=p.library_id WHERE l.enabled=1 "
                "AND p.lifecycle_status='active' AND a.schema_version=6 "
                "AND a.score_kind='semantic' LIMIT 1"
            ).fetchone() is not None
            roots = connection.execute(
                """
                SELECT l.root_path,s.root_path AS scanned_root,s.status,s.full_census,s.root_accessible,
                       s.root_readable,s.cancelled,s.major_io_errors,s.failed_count
                FROM libraries l LEFT JOIN scan_runs s ON s.id=(
                    SELECT latest.id FROM scan_runs latest WHERE latest.library_id=l.id
                    ORDER BY latest.started_at DESC,latest.rowid DESC LIMIT 1
                ) WHERE l.enabled=1
                """
            ).fetchall() if not has_photos else []
        verified_empty = not has_photos and bool(roots) and all(
            row["status"] == "completed" and row["scanned_root"] == row["root_path"]
            and row["full_census"] == 1
            and row["root_accessible"] == 1 and row["root_readable"] == 1
            and row["cancelled"] == 0 and row["major_io_errors"] == 0
            and row["failed_count"] == 0 and Path(row["root_path"]).is_dir()
            for row in roots
        )
        kind = ("empty_library" if verified_empty else
                "analysis_required" if has_photos and not has_analysis and not photo_only else
                "no_eligible_photos")
        return {
            "schema_version": 1, "kind": kind, "target_date": target_date,
            "config_version": int(config_version),
            "message": {
                "empty_library": "照片庫沒有照片，請加入照片",
                "analysis_required": "照片尚未完成必要分析，暫停換圖",
                "no_eligible_photos": "暫無符合條件的照片，保留目前畫面",
            }[kind],
        }

    def transient_recovery_for_device(
        self,
        *,
        device_id: str,
        target_date: str,
        config_version: int,
    ) -> dict[str, Any] | None:
        """Return durable cross-Job transient state for one exact identity."""

        with self.database.session() as connection:
            row = connection.execute(
                """
                SELECT status,snapshot_json
                FROM device_offline_schedules
                WHERE device_id=? AND target_date=? AND config_version=?
                LIMIT 1
                """,
                (device_id, self._date(target_date).isoformat(), int(config_version)),
            ).fetchone()
        if row is None or str(row["status"]) == "ready":
            return None
        state = self._snapshot_dict(row["snapshot_json"]).get("transient_recovery")
        return dict(state) if isinstance(state, dict) else None

    def transient_retry_deadline(self, *, device_id: str, target_date: str, config_version: int,
                                 now: datetime) -> datetime | None:
        identity = (device_id, self._date(target_date).isoformat(), int(config_version))
        state = self.transient_recovery_for_device(
            device_id=device_id, target_date=target_date, config_version=config_version
        )
        if state is None:
            return None

        def parse_retry(values):
            try:
                value = datetime.fromisoformat(str(values["next_retry_at"]))
                return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
            except (KeyError, TypeError, ValueError, OverflowError):
                return None

        deadline = parse_retry(state)
        if deadline is not None:
            return deadline
        with self.database.transaction(operation="repair_retry_deadline") as connection:
            row = connection.execute(
                "SELECT id,snapshot_json FROM device_offline_schedules WHERE device_id=? AND target_date=? "
                "AND config_version=? AND status<>'ready'", identity
            ).fetchone()
            if row is None:
                return None
            snapshot = self._snapshot_dict(row["snapshot_json"])
            current = snapshot.get("transient_recovery")
            if not isinstance(current, dict):
                return None
            deadline = parse_retry(current)
            if deadline is None:
                deadline = (now if now.tzinfo else now.replace(tzinfo=timezone.utc)) + timedelta(minutes=10)
                current.update(next_retry_at=deadline.isoformat(), retry_repair="invalid_retry_timestamp")
                connection.execute("UPDATE device_offline_schedules SET snapshot_json=? WHERE id=?",
                                   (json.dumps(snapshot, ensure_ascii=False), row["id"]))
            return deadline

    def transient_recovery_blocks_retry(self, *, device_id: str, target_date: str, config_version: int,
                                        now: datetime) -> bool:
        deadline = self.transient_retry_deadline(device_id=device_id, target_date=target_date,
                                                 config_version=config_version, now=now)
        return deadline is not None and (now if now.tzinfo else now.replace(tzinfo=timezone.utc)) < deadline

    def record_transient_exhausted(
        self,
        *,
        device_id: str,
        target_date: str,
        config_version: int,
        now: datetime,
        connection=None,
    ) -> dict[str, Any]:
        """Persist bounded cross-Job recovery after an offline Job exhausts."""

        current = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        exhausted_at = current.astimezone(timezone.utc)
        exhausted_iso = exhausted_at.isoformat()
        day = self._date(target_date).isoformat()
        context = nullcontext(connection) if connection is not None else self.database.transaction()
        with context as active_connection:
            existing = active_connection.execute(
                """
                SELECT id,status,snapshot_json FROM device_offline_schedules
                WHERE device_id=? AND target_date=? AND config_version=?
                """,
                (device_id, day, int(config_version)),
            ).fetchone()
            if existing is not None and str(existing["status"]) == "ready":
                return {}
            if existing is None:
                device = active_connection.execute(
                    """
                    SELECT id,config_version,timezone,panel_profile,rotation,schedule_times_json,
                           prefetch_lead_minutes,button_wake_action,offline_schedule_version,
                           minimum_schedule_gap_minutes,sync_strategy,sync_time
                    FROM devices WHERE id=? AND enabled=1
                    """,
                    (device_id,),
                ).fetchone()
                if device is None:
                    raise KeyError(device_id)
                if int(device["config_version"]) != int(config_version):
                    raise ValueError("DISPLAY-CONFIG-RACE 裝置設定已變更，拒絕記錄離線重試")
                schedule_id = str(uuid4())
                snapshot = {}
                created_at = exhausted_iso
                device_values = device
            else:
                schedule_id = str(existing["id"])
                snapshot = self._snapshot_dict(existing["snapshot_json"])
                created_at = None
                device_values = None
            previous = snapshot.get("transient_recovery")
            try:
                previous_count = int(previous.get("failure_count", 0)) if isinstance(previous, dict) else 0
            except (TypeError, ValueError):
                previous_count = 0
            failure_count = max(0, previous_count) + 1
            backoff_seconds = min(
                TRANSIENT_RETRY_CAP_SECONDS,
                TRANSIENT_RETRY_BASE_SECONDS * (2 ** min(failure_count - 1, 3)),
            )
            next_retry_at = exhausted_at + timedelta(seconds=backoff_seconds)
            state = {
                "failure_count": failure_count,
                "last_exhausted_at": exhausted_iso,
                "next_retry_at": next_retry_at.isoformat(),
                "backoff_seconds": backoff_seconds,
            }
            snapshot["transient_recovery"] = state
            snapshot_json = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            if existing is None:
                active_connection.execute(
                    """
                    INSERT INTO device_offline_schedules(
                        id,device_id,target_date,config_version,timezone,status,created_at,updated_at,
                        panel_profile,rotation,schedule_times_json,prefetch_lead_minutes,
                        button_wake_action,offline_schedule_version,minimum_schedule_gap_minutes,
                        sync_strategy,sync_time,snapshot_json,terminal_outcome_code
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        schedule_id,
                        device_id,
                        day,
                        int(config_version),
                        str(device_values["timezone"]),
                        "failed",
                        created_at,
                        exhausted_iso,
                        str(device_values["panel_profile"]),
                        int(device_values["rotation"]),
                        str(device_values["schedule_times_json"] or "[]"),
                        int(device_values["prefetch_lead_minutes"]),
                        str(device_values["button_wake_action"]),
                        int(device_values["offline_schedule_version"]),
                        int(device_values["minimum_schedule_gap_minutes"] or MINIMUM_SCHEDULE_GAP_MINUTES),
                        str(device_values["sync_strategy"] or "first_display_lead"),
                        device_values["sync_time"],
                        snapshot_json,
                        None,
                    ),
                )
            else:
                cursor = active_connection.execute(
                    """
                    UPDATE device_offline_schedules
                    SET status='failed',updated_at=?,snapshot_json=?,terminal_outcome_code=NULL
                    WHERE id=? AND status IN ('preparing','failed')
                    """,
                    (exhausted_iso, snapshot_json, schedule_id),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError("OFFLINE-002 離線排程狀態已變更，拒絕覆寫 transient recovery")
            active_connection.execute(
                "UPDATE devices SET next_offline_prepare_at=? WHERE id=? AND config_version=? "
                "AND (next_offline_prepare_at IS NULL OR next_offline_prepare_at>?)",
                (next_retry_at.isoformat(), device_id, int(config_version), next_retry_at.isoformat()),
            )
        return state

    def clear_transient_recovery(
        self,
        *,
        device_id: str,
        target_date: str,
        config_version: int,
        connection=None,
    ) -> None:
        """Clear cross-Job transient history after a successful preparation."""

        day = self._date(target_date).isoformat()
        context = nullcontext(connection) if connection is not None else self.database.transaction()
        with context as active_connection:
            row = active_connection.execute(
                """
                SELECT id,snapshot_json FROM device_offline_schedules
                WHERE device_id=? AND target_date=? AND config_version=?
                """,
                (device_id, day, int(config_version)),
            ).fetchone()
            if row is None:
                return
            snapshot = self._snapshot_dict(row["snapshot_json"])
            if "transient_recovery" not in snapshot:
                return
            snapshot.pop("transient_recovery", None)
            active_connection.execute(
                "UPDATE device_offline_schedules SET snapshot_json=? WHERE id=?",
                (json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")), str(row["id"])),
            )

    def claim_terminal_outcome_retry(
        self,
        *,
        terminal_outcome: dict[str, Any] | None,
        device_id: str,
        target_date: str,
        config_version: int,
        now: datetime,
        retry_after_seconds: int = SHORTAGE_RETRY_COOLDOWN_SECONDS,
        connection=None,
    ) -> bool:
        """Atomically claim one recovery window after a shortage cooldown."""

        if terminal_outcome is None:
            return False
        outcome_code = str(terminal_outcome.get("terminal_outcome_code"))
        if outcome_code not in RECOVERABLE_SHORTAGE_CODES:
            return False
        try:
            updated_at = datetime.fromisoformat(str(terminal_outcome["updated_at"]))
            schedule_id = str(terminal_outcome["id"])
        except (KeyError, TypeError, ValueError):
            return False
        if updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=timezone.utc)
        current = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        cooldown = max(0, int(retry_after_seconds))
        cooldown_expires_at = updated_at.astimezone(timezone.utc) + timedelta(seconds=cooldown)
        if current.astimezone(timezone.utc) < cooldown_expires_at:
            return False
        claimed_at = current.astimezone(timezone.utc).isoformat()
        context = nullcontext(connection) if connection is not None else self.database.transaction()
        with context as active_connection:
            cursor = active_connection.execute(
                """
                UPDATE device_offline_schedules
                SET updated_at=?
                WHERE id=? AND device_id=? AND target_date=? AND config_version=?
                  AND status='failed' AND terminal_outcome_code=? AND updated_at=?
                """,
                (
                    claimed_at,
                    schedule_id,
                    device_id,
                    self._date(target_date).isoformat(),
                    int(config_version),
                    outcome_code,
                    str(terminal_outcome["updated_at"]),
                ),
            )
            if cursor.rowcount:
                next_deadline = (current.astimezone(timezone.utc) + timedelta(seconds=cooldown)).isoformat()
                active_connection.execute(
                    "UPDATE devices SET next_offline_prepare_at=? WHERE id=? AND config_version=? "
                    "AND (next_offline_prepare_at IS NULL OR next_offline_prepare_at>?)",
                    (next_deadline, device_id, int(config_version), next_deadline),
                )
        return bool(cursor.rowcount)

    def record_terminal_outcome(
        self,
        *,
        device_id: str,
        target_date: str,
        config_version: int,
        outcome_code: str,
        message: str,
    ) -> dict[str, Any]:
        """Persist deterministic shortage without creating a partial playlist."""

        normalized_code = str(outcome_code).strip()
        if normalized_code not in TERMINAL_PREPARATION_OUTCOMES:
            raise ValueError("DEVICE-008 terminal preparation outcome 不合法")
        day = self._date(target_date).isoformat()
        now = datetime.now(timezone.utc).isoformat()
        with self.database.transaction() as connection:
            device = connection.execute(
                """
                SELECT id,config_version,timezone,panel_profile,rotation,schedule_times_json,
                       prefetch_lead_minutes,button_wake_action,offline_schedule_version,
                       minimum_schedule_gap_minutes,sync_strategy,sync_time
                FROM devices WHERE id=? AND enabled=1
                """,
                (device_id,),
            ).fetchone()
            if device is None:
                raise KeyError(device_id)
            if int(device["config_version"]) != int(config_version):
                raise ValueError("DISPLAY-CONFIG-RACE 裝置設定已變更，拒絕記錄離線結果")
            existing = connection.execute(
                """
                SELECT id,status FROM device_offline_schedules
                WHERE device_id=? AND target_date=? AND config_version=?
                """,
                (device_id, day, int(config_version)),
            ).fetchone()
            if existing is not None and str(existing["status"]) == "ready":
                return {"status": "ready", "idempotent": True, "id": str(existing["id"])}
            schedule_id = str(existing["id"]) if existing is not None else str(uuid4())
            snapshot = {
                "config_version": int(config_version),
                "outcome_code": normalized_code,
                "message": str(message)[:500],
            }
            connection.execute(
                """
                INSERT INTO device_offline_schedules(
                    id,device_id,target_date,config_version,timezone,status,created_at,updated_at,
                    panel_profile,rotation,schedule_times_json,prefetch_lead_minutes,
                    button_wake_action,offline_schedule_version,minimum_schedule_gap_minutes,
                    sync_strategy,sync_time,snapshot_json,terminal_outcome_code
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(device_id,target_date,config_version) DO UPDATE SET
                    status='failed',updated_at=excluded.updated_at,
                    snapshot_json=excluded.snapshot_json,
                    terminal_outcome_code=excluded.terminal_outcome_code
                """,
                (
                    schedule_id,
                    device_id,
                    day,
                    int(config_version),
                    str(device["timezone"]),
                    "failed",
                    now,
                    now,
                    str(device["panel_profile"]),
                    int(device["rotation"]),
                    str(device["schedule_times_json"] or "[]"),
                    int(device["prefetch_lead_minutes"]),
                    str(device["button_wake_action"]),
                    int(device["offline_schedule_version"]),
                    int(device["minimum_schedule_gap_minutes"] or MINIMUM_SCHEDULE_GAP_MINUTES),
                    str(device["sync_strategy"] or "first_display_lead"),
                    device["sync_time"],
                    json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    normalized_code,
                ),
            )
            next_deadline = (
                datetime.fromisoformat(now) + timedelta(seconds=SHORTAGE_RETRY_COOLDOWN_SECONDS)
            ).isoformat()
            connection.execute(
                "UPDATE devices SET next_offline_prepare_at=? WHERE id=? AND config_version=? "
                "AND (next_offline_prepare_at IS NULL OR next_offline_prepare_at>?)",
                (next_deadline, device_id, int(config_version), next_deadline),
            )
        return {
            "status": "completed",
            "outcome": "no_content",
            "outcome_code": normalized_code,
            "idempotent": existing is not None,
        }

    def ready_for_device(
        self,
        *,
        device_id: str,
        target_date: str,
        config_version: int,
    ) -> dict[str, Any] | None:
        """Return an exact ready day used by scheduler idempotency checks."""

        with self.database.session() as connection:
            row = connection.execute(
                """
                SELECT device_offline_schedules.id AS id FROM device_offline_schedules
                JOIN devices d ON d.id=device_offline_schedules.device_id
                WHERE device_offline_schedules.device_id=?
                  AND device_offline_schedules.target_date=?
                  AND device_offline_schedules.config_version=?
                  AND device_offline_schedules.status='ready'
                  AND d.delivery_mode='inktime_offline_schedule'
                  AND d.offline_prefetch_allowed=1
                ORDER BY device_offline_schedules.updated_at DESC,
                         device_offline_schedules.id DESC LIMIT 1
                """,
                (device_id, self._date(target_date).isoformat(), int(config_version)),
            ).fetchone()
            return self._row(connection, str(row["id"])) if row else None

    @staticmethod
    def _is_future_item(value: object, now: str) -> bool:
        if not value:
            return False
        try:
            item_time = datetime.fromisoformat(str(value))
            current_time = datetime.fromisoformat(str(now))
        except (TypeError, ValueError):
            return False
        if item_time.tzinfo is None:
            item_time = item_time.replace(tzinfo=timezone.utc)
        if current_time.tzinfo is None:
            current_time = current_time.replace(tzinfo=timezone.utc)
        return item_time.astimezone(timezone.utc) > current_time.astimezone(timezone.utc)

    def _supersede_previous_schedule_items(
        self, connection, *, device_id: str, target_date: str, schedule_id: str, now: str
    ) -> int:
        old_schedules = connection.execute(
            """
            SELECT id FROM device_offline_schedules
            WHERE device_id=? AND target_date=? AND id<>? AND status IN ('preparing','ready')
            """,
            (device_id, target_date, schedule_id),
        ).fetchall()
        if not old_schedules:
            return 0
        old_ids = [str(row["id"]) for row in old_schedules]
        placeholders = ",".join("?" for _ in old_ids)
        connection.execute(
            f"UPDATE device_offline_schedules SET status='cancelled',updated_at=? "  # noqa: S608
            f"WHERE id IN ({placeholders})",
            (now, *old_ids),
        )
        items = connection.execute(
            f"SELECT id,status,display_after,delivery_mode,offline_slot,offline_schedule_id "  # noqa: S608
            f"FROM device_content_queue_items WHERE device_id=? AND offline_schedule_id IN ({placeholders}) "
            "AND status NOT IN ('DISPLAYED','FAILED','EXPIRED','CANCELLED') ORDER BY id",
            (device_id, *old_ids),
        ).fetchall()
        cancelled = 0
        for item in items:
            if not self._is_future_item(item["display_after"], now):
                continue
            item_id = str(item["id"])
            connection.execute(
                "UPDATE device_content_queue_items SET status='CANCELLED',last_error_code='QUEUE-005',updated_at=? WHERE id=?",
                (now, item_id),
            )
            payload = {
                "reason": "device_schedule_changed",
                "change_kind": "offline_schedule_reprepared",
                "offline_slot": item["offline_slot"],
                "offline_schedule_id": item["offline_schedule_id"],
                "target_date": target_date,
            }
            connection.execute(
                "INSERT OR IGNORE INTO device_content_queue_events(queue_item_id,device_id,event_type,idempotency_key,payload_json,created_at) VALUES (?,?,?,?,?,?)",
                (
                    item_id,
                    device_id,
                    "FUTURE_SLOT_SUPERSEDED",
                    f"FUTURE_SLOT_SUPERSEDED:{device_id}:{item_id}",
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    now,
                ),
            )
            connection.execute(
                "UPDATE rollout_targets SET status='cancelled_future_schedule',last_error_code='QUEUE-005',updated_at=? WHERE queue_item_id=?",
                (now, item_id),
            )
            cancelled += 1
        return cancelled

    def prepare_day(
        self,
        *,
        device_id: str,
        target_date: str,
        release_ids: Sequence[str],
        expected_config_version: int | None = None,
    ) -> dict[str, Any]:
        day = self._date(target_date)
        if not 1 <= len(release_ids) <= MAX_PREPARED_SLOTS:
            raise ValueError("DEVICE-008 一日離線排程最多 24 個 Slot")
        normalized_release_ids = [str(value).strip() for value in release_ids]
        if any(_RELEASE_ID.fullmatch(value) is None for value in normalized_release_ids):
            raise ValueError("QUEUE-002 Release ID 不合法")
        if len(set(normalized_release_ids)) != len(normalized_release_ids):
            raise ValueError("DEVICE-008 一個 Slot 不可重複使用同一 Release")
        now = datetime.now(timezone.utc).isoformat()
        with self.database.session() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                device = connection.execute(
                    """
                    SELECT timezone,config_version,delivery_mode,offline_prefetch_allowed,
                           panel_profile,rotation,schedule_times_json,prefetch_lead_minutes,
                           button_wake_action,offline_schedule_version,
                           minimum_schedule_gap_minutes,sync_strategy,sync_time,
                           offline_schedule_max_slots,offline_schedule_capability_state
                    FROM devices WHERE id=? AND enabled=1
                    """,
                    (device_id,),
                ).fetchone()
                if device is None:
                    raise KeyError(device_id)
                current_config_version = int(device["config_version"])
                if expected_config_version is not None and current_config_version != int(
                    expected_config_version
                ):
                    raise ValueError("DISPLAY-CONFIG-RACE 裝置設定已變更，拒絕提交舊離線排程")
                if str(device["delivery_mode"]) != "inktime_offline_schedule" or not bool(
                    device["offline_prefetch_allowed"]
                ):
                    raise ValueError("QUEUE-005 裝置未啟用離線排程或 Prefetch")
                if not offline_schedule_capability_is_usable(device["offline_schedule_capability_state"]):
                    raise ValueError("DEVICE-008 裝置離線 Slot 能力尚未確認，拒絕建立 Playlist")
                try:
                    configured_times = json.loads(str(device["schedule_times_json"] or "[]"))
                except (TypeError, ValueError, json.JSONDecodeError) as exc:
                    raise ValueError("DEVICE-008 裝置 schedule_times 不可解析") from exc
                minimum_gap_minutes = int(
                    device["minimum_schedule_gap_minutes"] or MINIMUM_SCHEDULE_GAP_MINUTES
                )
                maximum_slots = resolve_offline_schedule_max_slots(
                    {"offline_schedule_max_slots": device["offline_schedule_max_slots"]}
                )
                sync_strategy, sync_time = normalize_sync_strategy(
                    str(device["sync_strategy"] or "first_display_lead"), device["sync_time"]
                )
                next_times = self.times_for_date(day + timedelta(days=1), configured_times)
                next_first = resolved_slot_datetimes(
                    day + timedelta(days=1), next_times, str(device["timezone"]),
                    minimum_gap_minutes=minimum_gap_minutes, maximum_slots=maximum_slots,
                )[0]
                configured_times = self.times_for_date(day, configured_times)
                configured_times = validate_offline_schedule(
                    configured_times,
                    maximum=maximum_slots,
                    minimum_gap_minutes=minimum_gap_minutes,
                )
                if len(normalized_release_ids) != len(configured_times):
                    raise ValueError("DEVICE-008 Release 數量必須等於裝置 schedule_times 數量")
                resolved_starts = resolved_slot_datetimes(day, configured_times, str(device["timezone"]),
                                                         minimum_gap_minutes=minimum_gap_minutes, maximum_slots=maximum_slots)
                playlist_version = self.playlist_version(
                    device_id=device_id,
                    target_date=day.isoformat(),
                    config_version=current_config_version,
                    schedule_times=configured_times,
                    release_ids=normalized_release_ids,
                )
                existing = connection.execute(
                    """
                    SELECT id,status FROM device_offline_schedules
                    WHERE device_id=? AND target_date=? AND config_version=?
                    """,
                    (device_id, day.isoformat(), current_config_version),
                ).fetchone()
                if existing is not None and str(existing["status"]) == "ready":
                    existing_row = self._row(connection, str(existing["id"])) or {}
                    if str(existing_row.get("playlist_version") or "") == playlist_version:
                        return existing_row
                    raise ValueError(
                        "QUEUE-005 相同裝置、日期與設定版本已有不同 Playlist；請只替換指定 Slot"
                    )
                schedule_id = str(existing["id"]) if existing is not None else str(uuid4())
                snapshot = {
                    "panel_profile": str(device["panel_profile"]),
                    "rotation": int(device["rotation"]),
                    "timezone": str(device["timezone"]),
                    "schedule_times": list(configured_times),
                    "next_first_slot_epoch": int(next_first.timestamp()),
                    "prefetch_lead_minutes": int(device["prefetch_lead_minutes"]),
                    "button_wake_action": str(device["button_wake_action"]),
                    "offline_schedule_version": int(device["offline_schedule_version"]),
                    "minimum_schedule_gap_minutes": minimum_gap_minutes,
                    "sync_strategy": sync_strategy,
                    "sync_time": sync_time,
                    "config_version": current_config_version,
                    "playlist_version": playlist_version,
                }
                connection.execute(
                    """
                    INSERT INTO device_offline_schedules(
                        id,device_id,target_date,config_version,timezone,status,created_at,updated_at,
                        panel_profile,rotation,schedule_times_json,prefetch_lead_minutes,
                        button_wake_action,offline_schedule_version,minimum_schedule_gap_minutes,
                        sync_strategy,sync_time,snapshot_json,terminal_outcome_code
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(device_id,target_date,config_version) DO UPDATE SET
                        status='preparing',updated_at=excluded.updated_at,
                        panel_profile=excluded.panel_profile,rotation=excluded.rotation,
                        schedule_times_json=excluded.schedule_times_json,
                        prefetch_lead_minutes=excluded.prefetch_lead_minutes,
                        button_wake_action=excluded.button_wake_action,
                        offline_schedule_version=excluded.offline_schedule_version,
                        minimum_schedule_gap_minutes=excluded.minimum_schedule_gap_minutes,
                        sync_strategy=excluded.sync_strategy,
                        sync_time=excluded.sync_time,
                        snapshot_json=excluded.snapshot_json,
                        terminal_outcome_code=NULL
                    """,
                    (
                        schedule_id,
                        device_id,
                        day.isoformat(),
                        current_config_version,
                        str(device["timezone"]),
                        "preparing",
                        now,
                        now,
                        str(device["panel_profile"]),
                        int(device["rotation"]),
                        json.dumps(configured_times, ensure_ascii=False, separators=(",", ":")),
                        int(device["prefetch_lead_minutes"]),
                        str(device["button_wake_action"]),
                        int(device["offline_schedule_version"]),
                        minimum_gap_minutes,
                        sync_strategy,
                        sync_time,
                        json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                        None,
                    ),
                )
                connection.execute(
                    "DELETE FROM device_offline_schedule_slots WHERE schedule_id=?", (schedule_id,)
                )
                # Current and future dates are independent queue owners.  A
                # retry may supersede only genuinely future items; displayed,
                # failed, and past items remain immutable history.
                cancelled = self._supersede_previous_schedule_items(
                    connection,
                    device_id=device_id,
                    target_date=day.isoformat(),
                    schedule_id=schedule_id,
                    now=now,
                )
                queue = connection.execute(
                    "SELECT depth,queue_version FROM device_content_queues WHERE device_id=?",
                    (device_id,),
                ).fetchone()
                if queue is None:
                    connection.execute(
                        "INSERT INTO device_content_queues(device_id,depth,updated_at) VALUES (?,?,?)",
                        (device_id, max(3, len(normalized_release_ids)), now),
                    )
                    queue = connection.execute(
                        "SELECT depth,queue_version FROM device_content_queues WHERE device_id=?",
                        (device_id,),
                    ).fetchone()
                if int(queue["depth"]) < len(normalized_release_ids):
                    raise ValueError("QUEUE-005 Queue depth 小於離線 Slot 數量")
                queue_version = int(queue["queue_version"]) + (1 if cancelled else 0)
                next_position = int(
                    connection.execute(
                        "SELECT COALESCE(MAX(position),0) FROM device_content_queue_items WHERE device_id=?",
                        (device_id,),
                    ).fetchone()[0]
                )
                deadlines = slot_deadlines(
                    day,
                    configured_times,
                    str(device["timezone"]),
                    grace_minutes=15,
                    next_schedule_times=next_times,
                    minimum_gap_minutes=minimum_gap_minutes,
                    maximum_slots=maximum_slots,
                )
                target_end_utc = datetime.combine(
                    day + timedelta(days=1),
                    time.min,
                    tzinfo=ZoneInfo(str(device["timezone"])),
                ).astimezone(timezone.utc)
                releases = {str(row["id"]): row for row in connection.execute(
                    "SELECT id,manifest_json FROM releases WHERE id IN (SELECT value FROM json_each(?)) "
                    "AND (status='published' OR (status='superseded' AND reconciliation_status='ok')) "
                    "AND reconciliation_status NOT IN ('payload_pruned','payload_missing') AND render_profile=?",
                    (json.dumps(normalized_release_ids), str(device["panel_profile"])),
                )}
                queued_releases = {str(row[0]) for row in connection.execute(
                    "SELECT release_id FROM device_content_queue_items WHERE device_id=? "
                    "AND release_id IN (SELECT value FROM json_each(?))",
                    (device_id, json.dumps(normalized_release_ids)),
                )}
                for slot_index, slot in enumerate(configured_times):
                    release_id = normalized_release_ids[slot_index]
                    release = releases.get(release_id)
                    if release is None:
                        raise ValueError("QUEUE-002 Release 不存在、未發布或 Profile 不相容")
                    entry = self._manifest_entry(str(release["manifest_json"]))
                    if release_id in queued_releases:
                        raise ValueError("QUEUE-005 Release 已存在於裝置 Queue 歷史，不可重複使用")
                    show_at = resolved_starts[slot_index].isoformat()
                    deadline = deadlines[slot_index]
                    # Download authorization must cover every payload in a
                    # current authoritative day schedule through the device's
                    # next legal sync. ACK/display deadlines remain the
                    # per-slot contract below; this separate queue expiry is
                    # bounded by the canonical local target-day end shared by
                    # the offline schedule API.
                    deadline_dt = datetime.fromisoformat(deadline)
                    if deadline_dt.tzinfo is None:
                        raise ValueError("QUEUE-005 離線排程 deadline 必須包含 timezone")
                    expires_at = max(
                        deadline_dt.astimezone(timezone.utc),
                        target_end_utc,
                    ).isoformat()
                    queue_item_id = str(uuid4())
                    position = next_position + slot_index + 1
                    connection.execute(
                        """
                        INSERT INTO device_content_queue_items(
                            id,device_id,release_id,position,priority,display_after,expires_at,status,
                            idempotency_key,delivery_mode,offline_prefetch_allowed,offline_slot,ack_deadline,
                            terminal_ack_retention,offline_schedule_id,created_at,updated_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            queue_item_id,
                            device_id,
                            release_id,
                            position,
                            100,
                            show_at,
                            expires_at,
                            "READY",
                            f"offline:{schedule_id}:{slot_index}",
                            "offline_schedule",
                            1,
                            slot,
                            deadline,
                            (datetime.fromisoformat(deadline) + timedelta(days=7)).isoformat(),
                            schedule_id,
                            now,
                            now,
                        ),
                    )
                    connection.execute(
                        """
                        INSERT INTO device_offline_schedule_slots(
                            id,schedule_id,slot_index,show_at,release_id,queue_item_id,sha256,created_at
                        ) VALUES (?,?,?,?,?,?,?,?)
                        """,
                        (
                            str(uuid4()),
                            schedule_id,
                            slot_index,
                            show_at,
                            release_id,
                            queue_item_id,
                            str(entry["sha256"]).lower(),
                            now,
                        ),
                    )
                    queue_version += 1
                connection.execute(
                    """
                    UPDATE device_content_queues
                    SET queue_version=?,next_queued_release_id=?,updated_at=?
                    WHERE device_id=?
                    """,
                    (queue_version, normalized_release_ids[0], now, device_id),
                )
                connection.execute(
                    "UPDATE device_offline_schedules SET status='ready',terminal_outcome_code=NULL,updated_at=? WHERE id=?",
                    (now, schedule_id),
                )
                current = connection.execute(
                    """
                    SELECT config_version,panel_profile,rotation,timezone,schedule_times_json,
                           prefetch_lead_minutes,button_wake_action,offline_schedule_version,
                           minimum_schedule_gap_minutes,sync_strategy,sync_time,
                           next_offline_prepare_at
                    FROM devices WHERE id=? AND enabled=1
                    """,
                    (device_id,),
                ).fetchone()
                if current is None or (
                    int(current["config_version"]) != current_config_version
                    or str(current["panel_profile"]) != str(device["panel_profile"])
                    or int(current["rotation"]) != int(device["rotation"])
                    or str(current["timezone"]) != str(device["timezone"])
                    or str(current["schedule_times_json"]) != str(device["schedule_times_json"])
                    or int(current["prefetch_lead_minutes"]) != int(device["prefetch_lead_minutes"])
                    or str(current["button_wake_action"]) != str(device["button_wake_action"])
                    or int(current["offline_schedule_version"])
                    != int(device["offline_schedule_version"])
                    or int(current["minimum_schedule_gap_minutes"] or MINIMUM_SCHEDULE_GAP_MINUTES)
                    != minimum_gap_minutes
                    or str(current["sync_strategy"] or "first_display_lead") != sync_strategy
                    or (current["sync_time"] or None) != (sync_time or None)
                ):
                    raise ValueError("DISPLAY-CONFIG-RACE 裝置設定在離線排程提交前已變更")
                current_deadline = current["next_offline_prepare_at"]
                try:
                    deadline_is_future = (
                        current_deadline is not None
                        and datetime.fromisoformat(str(current_deadline)).astimezone(timezone.utc)
                        > datetime.fromisoformat(now)
                    )
                except (TypeError, ValueError):
                    deadline_is_future = False
                if not deadline_is_future:
                    connection.execute(
                        "UPDATE devices SET next_offline_prepare_at=? WHERE id=? AND config_version=?",
                        (
                            (datetime.fromisoformat(now) + timedelta(minutes=15)).isoformat(),
                            device_id,
                            current_config_version,
                        ),
                    )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
            result = self._row(connection, schedule_id)
            if result is None:
                raise RuntimeError("DEVICE-008 離線排程準備結果不存在")
            result["playlist_version"] = playlist_version
            return result

    def replace_slot(
        self,
        *,
        device_id: str,
        schedule_id: str,
        slot_index: int,
        release_id: str,
        expected_config_version: int | None = None,
    ) -> dict[str, Any]:
        """Replace one future playlist slot without reselecting its siblings."""

        if type(slot_index) is not int or slot_index < 0:
            raise ValueError("DEVICE-008 slot_index 不合法")
        normalized_release_id = str(release_id).strip()
        if _RELEASE_ID.fullmatch(normalized_release_id) is None:
            raise ValueError("QUEUE-002 Release ID 不合法")
        now = datetime.now(timezone.utc).isoformat()
        with self.database.session() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                schedule = connection.execute(
                    """
                    SELECT * FROM device_offline_schedules
                    WHERE id=? AND device_id=? AND status='ready'
                    """,
                    (schedule_id, device_id),
                ).fetchone()
                if schedule is None:
                    raise KeyError(schedule_id)
                device = connection.execute(
                    "SELECT enabled,delivery_mode,offline_prefetch_allowed,config_version,offline_schedule_max_slots,offline_schedule_capability_state FROM devices WHERE id=?",
                    (device_id,),
                ).fetchone()
                if device is None or not bool(device["enabled"]):
                    raise KeyError(device_id)
                if (
                    str(device["delivery_mode"]) != "inktime_offline_schedule"
                    or not bool(device["offline_prefetch_allowed"])
                    or not offline_schedule_capability_is_usable(device["offline_schedule_capability_state"])
                    or int(device["config_version"]) != int(schedule["config_version"])
                ):
                    raise ValueError("DISPLAY-CONFIG-RACE 裝置設定已變更，拒絕替換舊排程 Slot")
                if expected_config_version is not None and int(schedule["config_version"]) != int(
                    expected_config_version
                ):
                    raise ValueError("DISPLAY-CONFIG-RACE 裝置設定已變更，拒絕替換舊排程 Slot")
                slot = connection.execute(
                    """
                    SELECT * FROM device_offline_schedule_slots
                    WHERE schedule_id=? AND slot_index=?
                    """,
                    (schedule_id, slot_index),
                ).fetchone()
                if slot is None:
                    raise IndexError(slot_index)
                queue_item = connection.execute(
                    "SELECT * FROM device_content_queue_items WHERE id=? AND device_id=?",
                    (slot["queue_item_id"], device_id),
                ).fetchone()
                if queue_item is None or str(queue_item["status"]) not in {"PENDING", "READY"}:
                    raise ValueError("QUEUE-005 已下載或已顯示的 Slot 不可替換")
                if not self._is_future_item(queue_item["display_after"], now):
                    raise ValueError("QUEUE-005 已到期或目前 Slot 不可替換")
                if str(slot["release_id"]) == normalized_release_id:
                    connection.execute("COMMIT")
                    return self._row(connection, schedule_id) or {}
                release = connection.execute(
                    """
                    SELECT id,manifest_json FROM releases
                    WHERE id=? AND (status='published' OR (status='superseded' AND reconciliation_status='ok'))
                      AND reconciliation_status NOT IN ('payload_pruned','payload_missing')
                      AND render_profile=?
                    """,
                    (normalized_release_id, str(schedule["panel_profile"])),
                ).fetchone()
                if release is None:
                    raise ValueError("QUEUE-002 Release 不存在、未發布或 Profile 不相容")
                duplicate = connection.execute(
                    """
                    SELECT 1 FROM device_content_queue_items
                    WHERE device_id=? AND release_id=? AND id<>?
                    LIMIT 1
                    """,
                    (device_id, normalized_release_id, slot["queue_item_id"]),
                ).fetchone()
                if duplicate is not None:
                    raise ValueError("QUEUE-005 Release 已存在於裝置 Queue 歷史，不可重複使用")
                entry = self._manifest_entry(str(release["manifest_json"]))
                connection.execute(
                    """
                    UPDATE device_content_queue_items
                    SET release_id=?,last_error_code=NULL,retry_count=0,updated_at=?
                    WHERE id=? AND device_id=? AND status IN ('PENDING','READY')
                    """,
                    (normalized_release_id, now, slot["queue_item_id"], device_id),
                )
                connection.execute(
                    """
                    UPDATE device_offline_schedule_slots
                    SET release_id=?,sha256=? WHERE id=? AND schedule_id=?
                    """,
                    (
                        normalized_release_id,
                        str(entry["sha256"]).lower(),
                        slot["id"],
                        schedule_id,
                    ),
                )
                release_rows = connection.execute(
                    """
                    SELECT slot_index,release_id FROM device_offline_schedule_slots
                    WHERE schedule_id=? ORDER BY slot_index
                    """,
                    (schedule_id,),
                ).fetchall()
                configured_times = json.loads(str(schedule["schedule_times_json"] or "[]"))
                configured_times = validate_offline_schedule(
                    configured_times,
                    maximum=resolve_offline_schedule_max_slots(
                        {"offline_schedule_max_slots": device["offline_schedule_max_slots"]}
                    ),
                    minimum_gap_minutes=int(
                        schedule["minimum_schedule_gap_minutes"] or MINIMUM_SCHEDULE_GAP_MINUTES
                    ),
                )
                if len(release_rows) != len(configured_times) or any(
                    row["slot_index"] != index or not row["release_id"] for index, row in enumerate(release_rows)
                ):
                    raise ValueError("QUEUE-005 離線排程時段不完整，拒絕替換")
                playlist_version = self.playlist_version(
                    device_id=device_id,
                    target_date=str(schedule["target_date"]),
                    config_version=int(schedule["config_version"]),
                    schedule_times=configured_times,
                    release_ids=[str(row["release_id"]) for row in release_rows],
                )
                # As on replay, rebuild from the validated slot rows even if the snapshot was damaged.
                snapshot = self._snapshot_dict(schedule["snapshot_json"])
                snapshot["playlist_version"] = playlist_version
                revision = snapshot.get("playlist_revision", 0)
                if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
                    revision = 0
                snapshot["playlist_revision"] = revision + 1
                connection.execute(
                    """
                    UPDATE device_offline_schedules SET snapshot_json=?,updated_at=? WHERE id=?
                    """,
                    (json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")), now, schedule_id),
                )
                connection.execute(
                    """
                    UPDATE device_content_queues
                    SET queue_version=queue_version+1,next_queued_release_id=CASE WHEN ?=0 THEN ? ELSE next_queued_release_id END,updated_at=?
                    WHERE device_id=?
                    """,
                    (slot_index, normalized_release_id, now, device_id),
                )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        with self.database.session() as connection:
            return self._row(connection, schedule_id) or {}

    def due_prefetch_devices(
        self, *, limit: int = 32, now: datetime | str | None = None
    ) -> tuple[list[dict[str, Any]], bool]:
        """Return only devices whose persisted prepare deadline has arrived.

        The legacy cursor table remains readable for migration compatibility,
        but it is deliberately not part of the runtime ownership path.  A
        bounded deadline query avoids scanning or writing every enabled
        offline device on every Scheduler tick.
        """

        bounded = max(1, min(int(limit), 128))
        fetch_limit = bounded + 1
        if now is None:
            current = datetime.now(timezone.utc)
        elif isinstance(now, datetime):
            current = now
        else:
            current = datetime.fromisoformat(str(now))
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        now_iso = current.astimezone(timezone.utc).isoformat()
        with self.database.session() as connection:
            rows = connection.execute(
                """
                SELECT id,name,timezone,schedule_times_json,prefetch_lead_minutes,config_version,
                       minimum_schedule_gap_minutes,sync_strategy,sync_time,offline_schedule_max_slots,
                       offline_schedule_capability_state,next_offline_prepare_at
                FROM devices
                WHERE enabled=1 AND delivery_mode='inktime_offline_schedule'
                  AND offline_prefetch_allowed=1
                  AND offline_schedule_capability_state IN ('unknown_12','confirmed_16','confirmed_24')
                  AND next_offline_prepare_at<=?
                ORDER BY next_offline_prepare_at,id LIMIT ?
                """,
                (now_iso, fetch_limit),
            ).fetchall()
        has_more = len(rows) > bounded
        return [dict(row) for row in rows[:bounded]], has_more

    def invalidate_prepare_deadlines_for_policy_change(self, *, connection) -> int:
        """Make eligible devices due after a runtime prepare-policy change.

        One guarded statement keeps the settings mutation atomic, excludes
        quarantined/disabled/non-offline devices, and avoids writes when the
        bootstrap deadline is already present.
        """

        cursor = connection.execute(
            """
            UPDATE devices
            SET next_offline_prepare_at=?
            WHERE enabled=1
              AND delivery_mode='inktime_offline_schedule'
              AND offline_prefetch_allowed=1
              AND offline_schedule_capability_state IN ('unknown_12','confirmed_16','confirmed_24')
              AND COALESCE(next_offline_prepare_at,'')<>?
            """,
            (OFFLINE_PREPARE_BOOTSTRAP_AT, OFFLINE_PREPARE_BOOTSTRAP_AT),
        )
        return int(cursor.rowcount)

    def set_next_prepare_deadline(
        self,
        device_id: str,
        deadline: datetime | str | None,
        *,
        config_version: int | None = None,
        connection=None,
    ) -> bool:
        """Persist a deadline only when it actually changes."""

        normalized: str | None
        if deadline is None:
            normalized = None
        elif isinstance(deadline, datetime):
            current = deadline if deadline.tzinfo is not None else deadline.replace(tzinfo=timezone.utc)
            normalized = current.astimezone(timezone.utc).isoformat()
        else:
            current = datetime.fromisoformat(str(deadline))
            if current.tzinfo is None:
                current = current.replace(tzinfo=timezone.utc)
            normalized = current.astimezone(timezone.utc).isoformat()
        context = nullcontext(connection) if connection is not None else self.database.transaction()
        with context as active_connection:
            if config_version is None:
                cursor = active_connection.execute(
                    """
                    UPDATE devices SET next_offline_prepare_at=?
                    WHERE id=? AND COALESCE(next_offline_prepare_at,'')<>COALESCE(?,'')
                    """,
                    (normalized, str(device_id), normalized),
                )
            else:
                cursor = active_connection.execute(
                    """
                    UPDATE devices SET next_offline_prepare_at=?
                    WHERE id=? AND config_version=?
                      AND COALESCE(next_offline_prepare_at,'')<>COALESCE(?,'')
                    """,
                    (normalized, str(device_id), int(config_version), normalized),
                )
        return bool(cursor.rowcount)

    def prefetch_cursor(self) -> str | None:
        with self.database.session() as connection:
            row = connection.execute(
                "SELECT last_device_id FROM device_offline_prefetch_cursors WHERE id=1"
            ).fetchone()
        return str(row["last_device_id"]) if row and row["last_device_id"] else None

    def advance_prefetch_cursor(self, device_id: str) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                """
                INSERT INTO device_offline_prefetch_cursors(id,last_device_id,updated_at)
                VALUES (1,?,?)
                ON CONFLICT(id) DO UPDATE SET
                    last_device_id=excluded.last_device_id,updated_at=excluded.updated_at
                """,
                (str(device_id), datetime.now(timezone.utc).isoformat()),
            )

    def reset_prefetch_cursor(self) -> None:
        with self.database.transaction() as connection:
            connection.execute("DELETE FROM device_offline_prefetch_cursors WHERE id=1")
