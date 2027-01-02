from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from uuid import uuid4
from zoneinfo import ZoneInfo

from PIL import Image
import pytest

import inktime.app.repositories.resilience as resilience_module


def _release(app, source_photo_id: str = "offline-ack") -> dict:
    staged = app.extensions["inktime_release_publisher"].publish(
        [(source_photo_id, Image.new("RGB", (480, 800), "white"))],
        profile_key="safe_4c",
        activate=False,
    )
    return app.extensions["inktime_release_coordinator"].publish(
        [staged], created_by="offline-ack-test", photo_ids=[source_photo_id]
    )[0]


def test_queue_idempotency_replays_terminal_item_and_rejects_changed_request(app):
    queue = app.extensions["inktime_resilience_repository"]
    device, _ = app.extensions["inktime_device_repository"].create("idempotent queue")
    queue.ensure_queue(device)
    first = _release(app, "idempotent-first")
    second = _release(app, "idempotent-second")
    item = queue.enqueue_release(device_id=device, release_id=first["release_id"], idempotency_key="same-key")
    with app.extensions["inktime_database"].transaction() as connection:
        connection.execute("UPDATE device_content_queue_items SET status='DISPLAYED' WHERE id=?", (item["id"],))
    replay = queue.enqueue_release(device_id=device, release_id=first["release_id"], idempotency_key="same-key")
    assert replay["id"] == item["id"]
    assert replay["status"] == "DISPLAYED"
    for changed in ({"release_id": second["release_id"]}, {"release_id": first["release_id"], "priority": 50}):
        with pytest.raises(ValueError, match="IDEMPOTENCY_CONFLICT"):
            queue.enqueue_release(device_id=device, idempotency_key="same-key", **changed)


def _ack(client, token: str, item_id: str, version: int, event: str, key: str, **extra):
    return client.post(
        "/api/device/v1/queue/ack",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "queue_item_id": item_id,
            "queue_version": version,
            "event": event,
            "idempotency_key": key,
            **extra,
        },
    )


def _batch_ack(client, token: str, events: list[dict]):
    return client.post(
        "/api/device/v1/queue/acks",
        headers={"Authorization": f"Bearer {token}"},
        json={"events": events},
    )


def test_queue_ack_batch_is_bounded_independent_and_idempotent(client, app):
    queue = app.extensions["inktime_resilience_repository"]
    device_id, token = app.extensions["inktime_device_repository"].create("batch ACK")
    foreign_id, _foreign_token = app.extensions["inktime_device_repository"].create("foreign ACK")
    release = _release(app, "batch-ack")
    foreign_release = _release(app, "foreign-batch-ack")
    queue.ensure_queue(device_id)
    queue.ensure_queue(foreign_id)
    item = queue.enqueue_release(device_id=device_id, release_id=release["release_id"])
    foreign_item = queue.enqueue_release(
        device_id=foreign_id,
        release_id=foreign_release["release_id"],
    )
    manifest = client.get(
        "/api/device/v1/queue/manifest",
        headers={"Authorization": f"Bearer {token}"},
    ).get_json()
    version = manifest["queue_version"]
    for invalid_release in (foreign_release["release_id"], None, 123):
        rejected = _ack(client, token, item["id"], version, "MANIFEST_RECEIVED",
                        "batch-0", release_id=invalid_release)
        assert rejected.status_code == 400
    events = [
        {
            "queue_item_id": item["id"],
            "queue_version": version,
            "event": event,
            "idempotency_key": f"batch-{index}",
        }
        for index, event in enumerate(
            ("MANIFEST_RECEIVED", "DOWNLOAD_STARTED", "DOWNLOAD_COMPLETED", "HASH_VERIFIED")
        )
    ]
    events.extend(
        [
            {
                "queue_item_id": foreign_item["id"],
                "queue_version": version,
                "event": "MANIFEST_RECEIVED",
                "idempotency_key": "foreign-batch",
            },
            {
                "queue_item_id": item["id"],
                "queue_version": version,
                "event": "NOT_AN_EVENT",
                "idempotency_key": "invalid-batch",
            },
        ]
    )

    response = _batch_ack(client, token, events)
    assert response.status_code == 200
    body = response.get_json()
    assert body["accepted"] == 4
    assert body["rejected"] == 2
    assert [result["index"] for result in body["results"]] == list(range(6))
    assert all(result["status"] == "accepted" for result in body["results"][:4])
    assert body["results"][4]["http_status"] == 403
    assert body["results"][4]["error_code"] == "QUEUE-002"
    assert body["results"][5]["error_code"] == "QUEUE-001"

    replay = _batch_ack(client, token, events[:4])
    assert replay.status_code == 200
    assert replay.get_json()["accepted"] == 4
    assert all(result["idempotent"] for result in replay.get_json()["results"])
    with app.extensions["inktime_database"].session() as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM device_content_queue_events WHERE queue_item_id=?",
            (item["id"],),
        ).fetchone()[0]
    assert count == 4

    too_many = _batch_ack(
        client,
        token,
        [events[0]] * 17,
    )
    assert too_many.status_code == 400


def test_delayed_terminal_ack_is_only_allowed_for_prefetched_offline_item(custom_device_schedule, client, app):
    device_id, token = app.extensions["inktime_device_repository"].create(
        "離線 ACK",
        delivery_mode="inktime_offline_schedule",
        offline_prefetch_allowed=True,
        schedule_times=["08:00"],
    )
    photo_id = "offline-ack-photo"
    library_id = str(uuid4())
    now = datetime.now(timezone.utc).isoformat()
    with app.extensions["inktime_database"].transaction() as connection:
        connection.execute(
            "INSERT INTO libraries(id,name,root_path,created_at,updated_at) VALUES (?,?,?,?,?)",
            (library_id, "ACK 測試照片", ".", now, now),
        )
        connection.execute(
            "INSERT INTO photos(id,library_id,relative_path,status,created_at,updated_at) VALUES (?,?,?,?,?,?)",
            (photo_id, library_id, "offline-ack.jpg", "analyzed", now, now),
        )
    release = _release(app, photo_id)
    queue = app.extensions["inktime_resilience_repository"]
    schedule_repository = app.extensions["inktime_offline_schedule_repository"]
    schedule_repository.prepare_day(
        device_id=device_id,
        target_date="2026-08-03",
        release_ids=[release["release_id"]],
    )
    with app.extensions["inktime_database"].session() as connection:
        item = connection.execute(
            "SELECT * FROM device_content_queue_items WHERE device_id=? ORDER BY position LIMIT 1",
            (device_id,),
        ).fetchone()
        connection.execute(
            "UPDATE device_content_queue_items SET ack_deadline=?,terminal_ack_retention=? WHERE id=?",
            (
                (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
                (datetime.now(timezone.utc) + timedelta(days=7)).isoformat(),
                item["id"],
            ),
        )
    item = dict(item)
    manifest = client.get(
        "/api/device/v1/queue/manifest",
        headers={"Authorization": f"Bearer {token}"},
    ).get_json()
    version = manifest["queue_version"]
    for index, event in enumerate(("MANIFEST_RECEIVED", "DOWNLOAD_COMPLETED", "HASH_VERIFIED")):
        assert _ack(client, token, item["id"], version, event, f"prepare-{index}").status_code == 200

    newer_release = _release(app, "offline-ack-newer")
    schedule_repository.prepare_day(
        device_id=device_id,
        target_date="2026-08-04",
        release_ids=[newer_release["release_id"]],
    )
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            "UPDATE device_content_queues SET current_release_id=?,current_displayed_at=?,last_known_good_release_id=?,last_known_good_displayed_at=? WHERE device_id=?",
            (
                newer_release["release_id"],
                (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
                newer_release["release_id"],
                (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
                device_id,
            ),
        )

    stale_progress = _ack(
        client,
        token,
        item["id"],
        version - 1,
        "DISPLAY_STARTED",
        "stale-progress",
        release_id=release["release_id"],
    )
    assert stale_progress.status_code == 200

    delayed_started = _ack(
        client,
        token,
        item["id"],
        version - 1,
        "DISPLAY_STARTED",
        "delayed-start",
        ack_mode="delayed_terminal",
        release_id=release["release_id"],
    )
    assert delayed_started.status_code == 400
    completed_epoch = int(datetime.now(timezone.utc).timestamp())
    delayed = _ack(
        client,
        token,
        item["id"],
        version - 1,
        "DISPLAY_COMPLETED",
        "delayed-completed",
        ack_mode="delayed_terminal",
        release_id=release["release_id"],
        event_epoch=completed_epoch,
    )
    assert delayed.status_code == 200
    replay = _ack(
        client,
        token,
        item["id"],
        version - 1,
        "DISPLAY_COMPLETED",
        "delayed-completed",
        ack_mode="delayed_terminal",
        release_id=release["release_id"],
    )
    assert replay.status_code == 200
    with app.extensions["inktime_database"].session() as connection:
        queue_head = connection.execute(
            "SELECT current_release_id FROM device_content_queues WHERE device_id=?", (device_id,)
        ).fetchone()
        event_count = connection.execute(
            "SELECT COUNT(*) FROM device_content_queue_events WHERE queue_item_id=? AND event_type='DISPLAY_COMPLETED'",
            (item["id"],),
        ).fetchone()[0]
        history_count = connection.execute(
            "SELECT COUNT(*) FROM display_history WHERE release_id=? AND selection_method='device_queue_ack'",
            (release["release_id"],),
        ).fetchone()[0]
        history = connection.execute(
            "SELECT history_date,displayed_at,metadata_json FROM display_history WHERE release_id=? AND selection_method='device_queue_ack'",
            (release["release_id"],),
        ).fetchone()
    assert queue_head["current_release_id"] == newer_release["release_id"]
    assert event_count == 1
    assert history_count == 1
    assert history["history_date"] == "2026-08-03"
    assert history["displayed_at"] == datetime.fromtimestamp(completed_epoch, timezone.utc).isoformat()
    assert json.loads(history["metadata_json"])["timestamp_source"] == "device_event"

    failed_device, failed_token = app.extensions["inktime_device_repository"].create(
        "離線失敗 ACK",
        delivery_mode="inktime_offline_schedule",
        offline_prefetch_allowed=True,
        schedule_times=["08:00"],
    )
    failed_release = _release(app, "offline-failed-ack")
    schedule_repository.prepare_day(
        device_id=failed_device,
        target_date="2026-08-03",
        release_ids=[failed_release["release_id"]],
    )
    with app.extensions["inktime_database"].session() as connection:
        failed_item = dict(
            connection.execute(
                "SELECT * FROM device_content_queue_items WHERE device_id=?",
                (failed_device,),
            ).fetchone()
        )
        failed_version = int(
            connection.execute(
                "SELECT queue_version FROM device_content_queues WHERE device_id=?",
                (failed_device,),
            ).fetchone()[0]
        )
        connection.execute(
            "UPDATE device_content_queue_items SET terminal_ack_retention=? WHERE id=?",
            ((datetime.now(timezone.utc) + timedelta(days=7)).isoformat(), failed_item["id"]),
        )
    failed_token_epoch = int(datetime.now(timezone.utc).timestamp())
    for index, event in enumerate(("MANIFEST_RECEIVED", "DOWNLOAD_COMPLETED", "HASH_VERIFIED")):
        assert _ack(
            client,
            failed_token,
            failed_item["id"],
            failed_version,
            event,
            f"failed-prepare-{index}",
        ).status_code == 200
    failed = _ack(
        client,
        failed_token,
        failed_item["id"],
        failed_version - 1,
        "DISPLAY_FAILED",
        "delayed-failed",
        ack_mode="delayed_terminal",
        release_id=failed_release["release_id"],
        event_epoch=failed_token_epoch,
        error_code="DISPLAY-TIMEOUT",
    )
    failed_replay = _ack(
        client,
        failed_token,
        failed_item["id"],
        failed_version - 1,
        "DISPLAY_FAILED",
        "delayed-failed",
        ack_mode="delayed_terminal",
        release_id=failed_release["release_id"],
        event_epoch=failed_token_epoch,
        error_code="DISPLAY-TIMEOUT",
    )
    assert failed.status_code == 200
    assert failed_replay.status_code == 200
    assert failed_replay.get_json()["idempotent"] is True
    with app.extensions["inktime_database"].session() as connection:
        failed_state = connection.execute(
            "SELECT status,COUNT(*) OVER () AS _count FROM device_content_queue_items WHERE id=?",
            (failed_item["id"],),
        ).fetchone()
        failed_event_count = connection.execute(
            "SELECT COUNT(*) FROM device_content_queue_events WHERE queue_item_id=? AND event_type='DISPLAY_FAILED'",
            (failed_item["id"],),
        ).fetchone()[0]
    assert failed_state["status"] == "FAILED"
    assert failed_event_count == 1

    ordinary, ordinary_token = app.extensions["inktime_device_repository"].create("一般 ACK")
    ordinary_release = _release(app, "ordinary-ack")
    queue.ensure_queue(ordinary)
    ordinary_item = queue.enqueue_release(device_id=ordinary, release_id=ordinary_release["release_id"])
    ordinary_manifest = client.get(
        "/api/device/v1/queue/manifest",
        headers={"Authorization": f"Bearer {ordinary_token}"},
    ).get_json()
    ordinary_delayed = _ack(
        client,
        ordinary_token,
        ordinary_item["id"],
        ordinary_manifest["queue_version"] - 1,
        "DISPLAY_COMPLETED",
        "ordinary-delayed",
        ack_mode="delayed_terminal",
        release_id=ordinary_release["release_id"],
    )
    assert ordinary_delayed.status_code == 409


def test_acknowledged_offline_item_survives_expiry_maintenance_until_retention(custom_device_schedule, client, app):
    target_date = datetime.now(ZoneInfo("Asia/Taipei")).date().isoformat()
    device_id, token = app.extensions["inktime_device_repository"].create(
        "維持延遲終端 ACK 的離線相框",
        delivery_mode="inktime_offline_schedule",
        offline_prefetch_allowed=True,
        schedule_times=["00:00"],
    )
    release = _release(app, "offline-ack-maintenance")
    schedule_repository = app.extensions["inktime_offline_schedule_repository"]
    schedule_repository.prepare_day(
        device_id=device_id,
        target_date=target_date,
        release_ids=[release["release_id"]],
    )
    future_retention = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
    with app.extensions["inktime_database"].session() as connection:
        item = dict(
            connection.execute(
                "SELECT * FROM device_content_queue_items WHERE device_id=?",
                (device_id,),
            ).fetchone()
        )
        version = int(
            connection.execute(
                "SELECT queue_version FROM device_content_queues WHERE device_id=?",
                (device_id,),
            ).fetchone()[0]
        )
        connection.execute(
            "UPDATE device_content_queue_items SET ack_deadline=?,terminal_ack_retention=? WHERE id=?",
            (
                (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
                future_retention,
                item["id"],
            ),
        )

    for index, event in enumerate(("MANIFEST_RECEIVED", "DOWNLOAD_COMPLETED", "HASH_VERIFIED")):
        assert _ack(client, token, item["id"], version, event, f"maintenance-{index}").status_code == 200

    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            "UPDATE device_content_queue_items SET expires_at=? WHERE id=?",
            ((datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(), item["id"]),
        )
        before = connection.execute(
            "SELECT status FROM device_content_queue_items WHERE id=?", (item["id"],)
        ).fetchone()
    assert before["status"] == "ACKNOWLEDGED"

    maintenance = app.extensions["inktime_resilience_repository"].expire_operational_data()
    assert maintenance["expired_queue_items"] == 0
    with app.extensions["inktime_database"].session() as connection:
        after = connection.execute(
            "SELECT status FROM device_content_queue_items WHERE id=?", (item["id"],)
        ).fetchone()
    assert after["status"] == "ACKNOWLEDGED"

    delayed = _ack(
        client,
        token,
        item["id"],
        version,
        "DISPLAY_COMPLETED",
        "maintenance-delayed-terminal",
        ack_mode="delayed_terminal",
        release_id=release["release_id"],
        event_epoch=int(datetime.now(timezone.utc).timestamp()),
    )
    assert delayed.status_code == 200


def test_cancelled_offline_item_requires_download_evidence_for_delayed_terminal(custom_device_schedule, client, app):
    repository = app.extensions["inktime_offline_schedule_repository"]
    no_evidence_device, no_evidence_token = app.extensions["inktime_device_repository"].create(
        "取消但未下載 ACK",
        delivery_mode="inktime_offline_schedule",
        offline_prefetch_allowed=True,
        schedule_times=["08:00"],
    )
    no_evidence_release = _release(app, "cancelled-without-evidence")
    repository.prepare_day(
        device_id=no_evidence_device,
        target_date="2026-08-03",
        release_ids=[no_evidence_release["release_id"]],
    )
    with app.extensions["inktime_database"].session() as connection:
        no_evidence_item = dict(
            connection.execute(
                "SELECT * FROM device_content_queue_items WHERE device_id=?",
                (no_evidence_device,),
            ).fetchone()
        )
        no_evidence_version = int(
            connection.execute(
                "SELECT queue_version FROM device_content_queues WHERE device_id=?",
                (no_evidence_device,),
            ).fetchone()[0]
        )
        connection.execute(
            "UPDATE device_content_queue_items SET status='CANCELLED',terminal_ack_retention=? WHERE id=?",
            (
                (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
                no_evidence_item["id"],
            ),
        )
    rejected = _ack(
        client,
        no_evidence_token,
        no_evidence_item["id"],
        no_evidence_version,
        "DISPLAY_COMPLETED",
        "cancelled-without-evidence-terminal",
        ack_mode="delayed_terminal",
        release_id=no_evidence_release["release_id"],
        event_epoch=int(datetime.now(timezone.utc).timestamp()),
    )
    assert rejected.status_code == 400

    evidence_device, evidence_token = app.extensions["inktime_device_repository"].create(
        "取消但已下載 ACK",
        delivery_mode="inktime_offline_schedule",
        offline_prefetch_allowed=True,
        schedule_times=["08:00"],
    )
    evidence_release = _release(app, "cancelled-with-evidence")
    repository.prepare_day(
        device_id=evidence_device,
        target_date="2026-08-03",
        release_ids=[evidence_release["release_id"]],
    )
    with app.extensions["inktime_database"].session() as connection:
        evidence_item = dict(
            connection.execute(
                "SELECT * FROM device_content_queue_items WHERE device_id=?",
                (evidence_device,),
            ).fetchone()
        )
        evidence_version = int(
            connection.execute(
                "SELECT queue_version FROM device_content_queues WHERE device_id=?",
                (evidence_device,),
            ).fetchone()[0]
        )
    for index, event in enumerate(("MANIFEST_RECEIVED", "DOWNLOAD_COMPLETED", "HASH_VERIFIED")):
        assert _ack(
            client,
            evidence_token,
            evidence_item["id"],
            evidence_version,
            event,
            f"cancelled-evidence-{index}",
        ).status_code == 200
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            "UPDATE device_content_queue_items SET status='CANCELLED',terminal_ack_retention=? WHERE id=?",
            (
                (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
                evidence_item["id"],
            ),
        )
    accepted = _ack(
        client,
        evidence_token,
        evidence_item["id"],
        evidence_version - 1,
        "DISPLAY_COMPLETED",
        "cancelled-with-evidence-terminal",
        ack_mode="delayed_terminal",
        release_id=evidence_release["release_id"],
        event_epoch=int(datetime.now(timezone.utc).timestamp()),
    )
    assert accepted.status_code == 200
    with app.extensions["inktime_database"].session() as connection:
        state = connection.execute(
            "SELECT status FROM device_content_queue_items WHERE id=?", (evidence_item["id"],)
        ).fetchone()
    assert state["status"] == "CANCELLED"


def test_queue_enqueue_requires_explicit_offline_schedule_ownership(custom_device_schedule, app):
    queue = app.extensions["inktime_resilience_repository"]
    online_device, _online_token = app.extensions["inktime_device_repository"].create("online scope")
    release = _release(app, "queue-scope")
    queue.ensure_queue(online_device)

    with pytest.raises(ValueError, match="delivery_mode"):
        queue.enqueue_release(
            device_id=online_device,
            release_id=release["release_id"],
            delivery_mode="invalid",
        )
    with pytest.raises(ValueError, match="offline_prefetch_allowed"):
        queue.enqueue_release(
            device_id=online_device,
            release_id=release["release_id"],
            delivery_mode="online_queue",
            offline_prefetch_allowed=True,
        )
    with pytest.raises(ValueError, match="offline_schedule_id"):
        queue.enqueue_release(
            device_id=online_device,
            release_id=release["release_id"],
            delivery_mode="online_queue",
            offline_schedule_id="not-allowed",
        )

    offline_device, _offline_token = app.extensions["inktime_device_repository"].create(
        "offline scope",
        delivery_mode="inktime_offline_schedule",
        offline_prefetch_allowed=True,
        schedule_times=["08:00"],
    )
    queue.ensure_queue(offline_device)
    with pytest.raises(ValueError, match="必須綁定 offline_schedule_id"):
        queue.enqueue_release(
            device_id=offline_device,
            release_id=release["release_id"],
            delivery_mode="offline_schedule",
            offline_prefetch_allowed=True,
        )
    with pytest.raises(ValueError, match="不屬於此裝置"):
        queue.enqueue_release(
            device_id=offline_device,
            release_id=release["release_id"],
            delivery_mode="offline_schedule",
            offline_prefetch_allowed=True,
            offline_schedule_id="wrong-owner",
        )

    schedule = app.extensions["inktime_offline_schedule_repository"].prepare_day(
        device_id=offline_device,
        target_date="2026-08-03",
        release_ids=[release["release_id"]],
    )
    duplicate = queue.enqueue_release(
        device_id=offline_device,
        release_id=release["release_id"],
        delivery_mode="offline_schedule",
        offline_prefetch_allowed=True,
        offline_schedule_id=schedule["schedule"]["id"],
    )
    assert duplicate["offline_schedule_id"] == schedule["schedule"]["id"]


def test_display_completed_pointer_uses_event_time_and_replay_keeps_one_history(app, monkeypatch):
    devices = app.extensions["inktime_device_repository"]
    queue = app.extensions["inktime_resilience_repository"]
    device_id, _token = devices.create("Pointer ordering")
    queue.ensure_queue(device_id, depth=4)
    now = datetime.now(timezone.utc).isoformat()
    library_id = str(uuid4())
    with app.extensions["inktime_database"].transaction() as connection:
        connection.execute(
            "INSERT INTO libraries(id,name,root_path,created_at,updated_at) VALUES (?,?,?,?,?)",
            (library_id, "Pointer photos", ".", now, now),
        )
        connection.executemany(
            "INSERT INTO photos(id,library_id,relative_path,status,created_at,updated_at) VALUES (?,?,?,?,?,?)",
            [
                (f"pointer-{letter}", library_id, f"pointer-{letter}.jpg", "analyzed", now, now)
                for letter in ("a", "b", "c", "d")
            ],
        )
    releases = [_release(app, f"pointer-{letter}") for letter in ("a", "b", "c", "d")]
    items = [
        queue.enqueue_release(device_id=device_id, release_id=release["release_id"])
        for release in releases
    ]
    version = int(queue.queue(device_id)["queue"]["queue_version"])

    def at(value: str):
        monkeypatch.setattr(resilience_module, "utc_now", lambda: value)

    for item, release in zip(items, releases, strict=True):
        at("2026-08-03T00:00:00+00:00")
        for index, event in enumerate(("MANIFEST_RECEIVED", "DOWNLOAD_COMPLETED", "HASH_VERIFIED")):
            queue.queue_ack(
                device_id=device_id,
                payload={
                    "queue_item_id": item["id"],
                    "queue_version": version,
                    "event": event,
                    "idempotency_key": f"{release['release_id']}-{index}",
                },
            )

    pointer_times = (
        "2026-08-03T08:00:00+00:00",
        "2026-08-03T12:00:00+00:00",
        "2026-08-03T16:00:00+00:00",
    )
    for item, release, displayed_at in zip(items[:3], releases[:3], pointer_times, strict=True):
        at(displayed_at)
        queue.queue_ack(
            device_id=device_id,
            payload={
                "queue_item_id": item["id"],
                "queue_version": version,
                "event": "DISPLAY_COMPLETED",
                "idempotency_key": f"display-{release['release_id']}",
            },
        )
        with app.extensions["inktime_database"].session() as connection:
            head = connection.execute(
                "SELECT current_release_id,current_displayed_at FROM device_content_queues WHERE device_id=?",
                (device_id,),
            ).fetchone()
        assert head["current_release_id"] == release["release_id"]
        assert head["current_displayed_at"] == displayed_at

    # A late terminal for the oldest display is recorded but cannot move the
    # current/LKG pointer back to its older event time.
    at("2026-08-03T07:00:00+00:00")
    late_payload = {
        "queue_item_id": items[0]["id"],
        "queue_version": version,
        "event": "DISPLAY_COMPLETED",
        "idempotency_key": "display-late-a",
    }
    queue.queue_ack(device_id=device_id, payload=late_payload)
    with pytest.raises(ValueError, match="顯示結果"):
        queue.queue_ack(device_id=device_id, payload={**late_payload, "display_skipped": True,
                                                       "skip_reason": "same_sha256"})
    assert queue.queue_ack(device_id=device_id, payload=late_payload)["idempotent"]

    at("2026-08-03T16:00:00+00:00")
    with pytest.raises(ValueError, match="相同 displayed_at"):
        queue.queue_ack(
            device_id=device_id,
            payload={
                "queue_item_id": items[3]["id"],
                "queue_version": version,
                "event": "DISPLAY_COMPLETED",
                "idempotency_key": "display-same-time-d",
            },
        )

    with app.extensions["inktime_database"].session() as connection:
        head = connection.execute(
            "SELECT current_release_id,current_displayed_at,last_known_good_release_id,last_known_good_displayed_at FROM device_content_queues WHERE device_id=?",
            (device_id,),
        ).fetchone()
        event_count = connection.execute(
            "SELECT COUNT(*) FROM device_content_queue_events WHERE queue_item_id=? AND event_type='DISPLAY_COMPLETED'",
            (items[0]["id"],),
        ).fetchone()[0]
        history_count = connection.execute(
            "SELECT COUNT(*) FROM display_history WHERE release_id=? AND selection_method='device_queue_ack'",
            (releases[0]["release_id"],),
        ).fetchone()[0]
    assert head["current_release_id"] == releases[2]["release_id"]
    assert head["current_displayed_at"] == pointer_times[2]
    assert head["last_known_good_release_id"] == releases[2]["release_id"]
    assert head["last_known_good_displayed_at"] == pointer_times[2]
    assert event_count == 2
    assert history_count == 1


def test_mode_transition_cancels_incompatible_active_delivery_with_audit(custom_device_schedule, app):
    devices = app.extensions["inktime_device_repository"]
    queue = app.extensions["inktime_resilience_repository"]
    online_id, _online_token = devices.create("online to offline")
    online_release = _release(app, "mode-online")
    queue.ensure_queue(online_id)
    online_item = queue.enqueue_release(device_id=online_id, release_id=online_release["release_id"])
    past_release = _release(app, "mode-online-past")
    past_item = queue.enqueue_release(device_id=online_id, release_id=past_release["release_id"])
    future_display = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    past_display = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    with app.extensions["inktime_database"].transaction() as connection:
        connection.execute(
            "UPDATE device_content_queue_items SET display_after=? WHERE id=?",
            (future_display, online_item["id"]),
        )
        connection.execute(
            "UPDATE device_content_queue_items SET display_after=? WHERE id=?",
            (past_display, past_item["id"]),
        )
    devices.update(
        online_id,
        name="online to offline",
        enabled=True,
        timezone_name="Asia/Taipei",
        schedule="08:00",
        schedule_times=["08:00"],
        delivery_mode="inktime_offline_schedule",
        offline_prefetch_allowed=True,
        rotation=0,
        panel_profile="safe_4c",
        prefetch_lead_minutes=5,
        button_wake_action="check_new",
    )
    with app.extensions["inktime_database"].session() as connection:
        cancelled_online = connection.execute(
            "SELECT status,last_error_code FROM device_content_queue_items WHERE id=?",
            (online_item["id"],),
        ).fetchone()
        transition_event = connection.execute(
            "SELECT event_type FROM device_content_queue_events WHERE queue_item_id=?",
            (online_item["id"],),
        ).fetchone()
        preserved_past = connection.execute(
            "SELECT status FROM device_content_queue_items WHERE id=?",
            (past_item["id"],),
        ).fetchone()
        preserved_past_events = connection.execute(
            "SELECT COUNT(*) FROM device_content_queue_events WHERE queue_item_id=?",
            (past_item["id"],),
        ).fetchone()[0]
    assert tuple(cancelled_online) == ("CANCELLED", "QUEUE-005")
    assert transition_event["event_type"] == "DELIVERY_MODE_TRANSITION_CANCELLED"
    assert preserved_past["status"] != "CANCELLED"
    assert preserved_past_events == 0
    with pytest.raises(ValueError, match="Enhanced offline"):
        queue.enqueue_release(device_id=online_id, release_id=online_release["release_id"])

    offline_id, _offline_token = devices.create(
        "offline to online",
        delivery_mode="inktime_offline_schedule",
        offline_prefetch_allowed=True,
        schedule_times=["08:00"],
    )
    offline_release = _release(app, "mode-offline")
    future_target_date = (datetime.now(timezone.utc).date() + timedelta(days=1)).isoformat()
    prepared = app.extensions["inktime_offline_schedule_repository"].prepare_day(
        device_id=offline_id,
        target_date=future_target_date,
        release_ids=[offline_release["release_id"]],
    )
    with app.extensions["inktime_database"].session() as connection:
        offline_item = connection.execute(
            "SELECT id FROM device_content_queue_items WHERE device_id=?",
            (offline_id,),
        ).fetchone()
    devices.update(
        offline_id,
        name="offline to online",
        enabled=True,
        timezone_name="Asia/Taipei",
        schedule="08:00",
        schedule_times=["08:00"],
        delivery_mode="legacy_online",
        offline_prefetch_allowed=False,
        rotation=0,
        panel_profile="safe_4c",
        prefetch_lead_minutes=5,
        button_wake_action="check_new",
    )
    with app.extensions["inktime_database"].session() as connection:
        cancelled_offline = connection.execute(
            "SELECT status FROM device_content_queue_items WHERE id=?",
            (offline_item["id"],),
        ).fetchone()
        transition_count = connection.execute(
            "SELECT COUNT(*) FROM device_content_queue_events WHERE queue_item_id=? AND event_type='DELIVERY_MODE_TRANSITION_CANCELLED'",
            (offline_item["id"],),
        ).fetchone()[0]
    assert cancelled_offline["status"] == "CANCELLED"
    assert transition_count == 1
    assert prepared["schedule"]["status"] == "ready"
