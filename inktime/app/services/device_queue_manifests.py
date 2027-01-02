from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any
from urllib.parse import quote

from inktime.app.core.paths import UnsafePathError
from inktime.app.core.logging import log_event, should_log_rate_limited
from inktime.app.repositories.resilience import ResilienceRepository
from inktime.app.services.device_releases import DeviceReleaseService


_ADVERTISED_QUEUE_STATES = {"READY", "AVAILABLE", "DOWNLOADED", "ACKNOWLEDGED"}
_GENERIC_QUEUE_MAX_ITEMS = 14
LOGGER = logging.getLogger("device_queue")


class DeviceQueueManifestService:
    """Compose queue rows with the centralized release authorization policy."""

    def __init__(
        self,
        repository: ResilienceRepository,
        release_service: DeviceReleaseService,
        observability: Any | None = None,
    ) -> None:
        self.repository = repository
        self.release_service = release_service
        self.observability = observability

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def _audit_skip(self, *, device_id: str, queue_item_id: str, reason: str) -> None:
        if self.observability is None:
            return
        try:
            self.observability.record(
                "WARNING",
                "device_queue",
                "queue_manifest_item_skipped",
                "Queue Manifest 略過未授權或無效項目",
                device_id=device_id,
                queue_item_id=queue_item_id,
                reason=reason[:80],
            )
        except Exception:  # audit failure must not expose internals or fail device delivery
            return

    def build_manifest(self, *, device_id: str, profile_key: str) -> dict[str, Any]:
        now = self._now()
        queue = self.repository.queue(device_id, online_due_at=now)
        if queue is None:
            return {
                "schema_version": 1,
                "queue_version": 0,
                "device_id": device_id,
                "generated_at": now,
                "items": [],
                "last_known_good_release_id": None,
            }

        items: list[dict[str, Any]] = []
        blocked = False
        for row in queue["items"]:
            item_id = str(row["id"])
            if row["status"] not in _ADVERTISED_QUEUE_STATES:
                continue
            if str(row["delivery_mode"] or "online_queue") != "online_queue":
                # Enhanced offline schedules have their own bounded endpoint;
                # never mix today and future schedule reservations into the
                # generic firmware manifest.
                self._audit_skip(
                    device_id=device_id,
                    queue_item_id=item_id,
                    reason="offline_schedule_separate_endpoint",
                )
                continue
            if len(items) >= _GENERIC_QUEUE_MAX_ITEMS:
                self._audit_skip(
                    device_id=device_id,
                    queue_item_id=item_id,
                    reason="generic_manifest_bound",
                )
                continue
            authorization = self.release_service.authorize_release_for_device(
                device_id=device_id,
                profile_key=profile_key,
                release_id=str(row["release_id"]),
            )
            if not authorization.allowed:
                blocked = not items
                self._audit_skip(
                    device_id=device_id,
                    queue_item_id=item_id,
                    reason=str(authorization.reason or "not_authorized"),
                )
                break  # Do not promote later online frames over a blocked head.
            try:
                payload = self.release_service.payload_entry_for_authorization(authorization)
            except (OSError, PermissionError, UnsafePathError, ValueError):
                blocked = not items
                self._audit_skip(
                    device_id=device_id,
                    queue_item_id=item_id,
                    reason="invalid_payload",
                )
                break
            filename = str(payload["name"])
            release_manifest = authorization.manifest or {}
            items.append(
                {
                    "queue_item_id": item_id,
                    "queue_status": str(row["status"]),
                    "release_id": str(row["release_id"]),
                    "display_after": row["display_after"],
                    "expires_at": row["expires_at"],
                    "delivery_mode": str(row["delivery_mode"] or "online_queue"),
                    "offline_prefetch_allowed": bool(row["offline_prefetch_allowed"]),
                    "offline_slot": row["offline_slot"],
                    "offline_schedule_id": row["offline_schedule_id"],
                    "ack_deadline": row["ack_deadline"],
                    "terminal_ack_retention": row["terminal_ack_retention"],
                    "priority": row["priority"],
                    "sha256": payload["sha256"],
                    "size": payload["size"],
                    "width": release_manifest.get("width"),
                    "height": release_manifest.get("height"),
                    "pixel_format": release_manifest.get("pixel_format"),
                    "render_profile": release_manifest.get("render_profile"),
                    "download_url": (
                        f"/api/device/v1/queue/items/{quote(item_id, safe='')}/files/"
                        f"{quote(filename, safe='')}"
                    ),
                }
            )
        result = {
            "schema_version": 1,
            "queue_version": queue["queue"]["queue_version"],
            "device_id": device_id,
            "generated_at": now,
            "items": items,
            "last_known_good_release_id": queue["queue"]["last_known_good_release_id"],
        }
        if blocked:
            result["head_blocked"] = True
        if should_log_rate_limited(f"queue-manifest:{device_id}", interval_seconds=60):
            log_event(
                LOGGER,
                logging.DEBUG,
                "Device queue manifest generated",
                event="queue_manifest_generated",
                device_id=device_id,
                operation="device_queue_manifest",
                details={
                    "queue_version": int(result["queue_version"]),
                    "item_count": len(items),
                },
            )
        return result
