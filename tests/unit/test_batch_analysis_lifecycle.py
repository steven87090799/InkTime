from __future__ import annotations

import json
from hashlib import sha256
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import threading
import time
import tracemalloc

from PIL import Image
import pytest

from inktime.app.domain.photos import PhotoPreprocessor
from inktime.app.providers.base import ProviderResponse, Usage, VisionProvider
from inktime.app.providers.openai_compatible import ProviderHTTPError
from inktime.app.repositories.analysis_batches import AnalysisBatchRepository
from inktime.app.repositories.analysis_reservations import AnalysisReservationConflict
from inktime.app.repositories.billable_operations import BillableOperationRepository
import inktime.app.services.batch_analysis as batch_analysis_module
from inktime.app.services.batch_analysis import BatchLifecycleError, stream_jsonl_shards
from inktime.app.workers.scanner import PhotoScanner
from tests.unit.test_analysis_schema import valid_result


class FakeBatchProvider(VisionProvider):
    name = "fake-batch"
    provider_id = "fake-batch"

    def __init__(self):
        self.custom_ids: list[str] = []
        self.deleted: list[str] = []
        self.downloads = 0
        self.recovered_batch_id = ""
        self.batch_counter = 0
        self.result = valid_result()

    def build_analysis_request_body(self, **kwargs):
        return {
            "model": kwargs["model"],
            "messages": [{"role": "user", "content": [{"type": "text", "text": "fake"}]}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "fake"}},
            "max_tokens": kwargs["max_tokens"],
        }

    def upload_batch_file(self, path: Path) -> str:
        self.custom_ids = [
            json.loads(line)["custom_id"] for line in path.read_text(encoding="utf-8").splitlines()
        ]
        return "file-input"

    def create_batch(self, input_file_id: str, **kwargs):
        self.batch_counter += 1
        return {
            "id": "remote-batch" if self.batch_counter == 1 else f"remote-batch-{self.batch_counter}",
            "status": "validating",
            "input_file_id": input_file_id,
            "request_counts": {"total": len(self.custom_ids), "completed": 0, "failed": 0},
        }

    def retrieve_batch(self, batch_id: str):
        return {
            "id": batch_id,
            "endpoint": "/v1/chat/completions",
            "status": "completed",
            "input_file_id": "file-input",
            "metadata": {
                "inktime_batch_id": self.recovered_batch_id,
                "inktime_version": "batch-lifecycle-v1",
            },
            "output_file_id": "file-output",
            "request_counts": {"total": len(self.custom_ids), "completed": len(self.custom_ids), "failed": 0},
        }

    def download_file_content(self, file_id: str, destination: Path) -> Path:
        self.downloads += 1
        destination.parent.mkdir(parents=True, exist_ok=True)
        result = self.result
        lines = []
        for custom_id in reversed(self.custom_ids):
            body = {
                "choices": [{"message": {"content": json.dumps(result, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            }
            lines.append(
                json.dumps(
                    {
                        "custom_id": custom_id,
                        "response": {"status_code": 200, "request_id": f"req-{custom_id}", "body": body},
                    },
                    ensure_ascii=False,
                )
            )
        destination.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return destination

    def delete_remote_file(self, file_id: str):
        self.deleted.append(file_id)
        return {"id": file_id, "deleted": True}

    def analyze(self, **kwargs):
        raise AssertionError("Fake Batch provider must not use synchronous analysis")

    def repair_json(self, **kwargs):
        raise AssertionError("Batch import must not repair with another model call")

    def submit_batch(self, requests, completion_window="24h"):
        raise AssertionError("production lifecycle must use streamed upload")

    def poll_batch(self, batch_id):
        return self.retrieve_batch(batch_id)

    def cancel_batch(self, batch_id):
        return {"id": batch_id, "status": "cancelled"}

    def estimate_cost(self, model, usage):
        return (usage.input_tokens + usage.output_tokens) / 100000.0

    def estimate_batch_cost(self, model, usage):
        return (usage.input_tokens + usage.output_tokens) / 200000.0

    def validate_config(self):
        return True, "ok"


class AmbiguousFakeBatchProvider(FakeBatchProvider):
    def __init__(self):
        super().__init__()
        self.create_calls = 0

    def create_batch(self, input_file_id: str, **kwargs):
        self.create_calls += 1
        self.recovered_batch_id = str((kwargs.get("metadata") or {}).get("inktime_batch_id") or "")
        raise ProviderHTTPError(
            "response lost after remote creation",
            "BATCH-SUBMISSION-UNKNOWN",
            ambiguous=True,
        )


class UploadUnknownFakeBatchProvider(FakeBatchProvider):
    def __init__(self):
        super().__init__()
        self.upload_calls = 0
        self.create_calls = 0
        self.remote_filename = ""
        self.input_bytes = 0
        self.file_id = "file-ambiguous"
        self.file_metadata: dict[str, object] = {}

    def upload_batch_file(self, path: Path, *, remote_filename: str | None = None) -> str:
        self.upload_calls += 1
        self.remote_filename = str(remote_filename or path.name)
        self.input_bytes = path.stat().st_size
        self.custom_ids = [
            json.loads(line)["custom_id"] for line in path.read_text(encoding="utf-8").splitlines()
        ]
        raise ProviderHTTPError(
            "file response lost after remote creation",
            "BATCH-UPLOAD-UNKNOWN",
            ambiguous=True,
        )

    def retrieve_file(self, file_id: str):
        return dict(
            self.file_metadata
            or {
                "id": file_id,
                "purpose": "batch",
                "filename": self.remote_filename,
                "bytes": self.input_bytes,
                "provider_id": "fake-batch",
            }
        )

    def create_batch(self, input_file_id: str, **kwargs):
        self.create_calls += 1
        return super().create_batch(input_file_id, **kwargs)


class CountingBatchProvider(FakeBatchProvider):
    def __init__(self):
        super().__init__()
        self.upload_calls = 0
        self.create_calls = 0
        self._counter_lock = threading.Lock()

    def upload_batch_file(self, path: Path, *, remote_filename: str | None = None) -> str:
        with self._counter_lock:
            self.upload_calls += 1
        self.custom_ids = [
            json.loads(line)["custom_id"] for line in path.read_text(encoding="utf-8").splitlines()
        ]
        return "file-counted"

    def create_batch(self, input_file_id: str, **kwargs):
        with self._counter_lock:
            self.create_calls += 1
        return super().create_batch(input_file_id, **kwargs)


def _prepare_photos(app, tmp_path, count=3):
    root = tmp_path / "photos"
    root.mkdir()
    for index in range(count):
        Image.new("RGB", (900, 600), (index % 256, (index * 3) % 256, (index * 7) % 256)).save(
            root / f"photo-{index}.jpg"
        )
    photos = app.extensions["inktime_photo_repository"]
    PhotoScanner(photos, PhotoPreprocessor(), app.extensions["inktime_thumbnail_cache"]).scan("照片", root)
    with app.extensions["inktime_database"].session() as connection:
        ids = [str(row[0]) for row in connection.execute("SELECT id FROM photos ORDER BY id").fetchall()]
        connection.executemany(
            "UPDATE photos SET eligible=1,exclusion_status='eligible',manual_override=0,"
            "blur_score=500,contrast=40,overexposed_ratio=0,underexposed_ratio=0 WHERE id=?",
            [(photo_id,) for photo_id in ids],
        )
    return ids


def _wire_fake(app, fake):
    # Batch lifecycle fixtures explicitly opt into manual paid analysis.
    app.extensions["inktime_settings_repository"].update(
        "analysis.execution_mode", "local_with_manual_ai", changed_by="test", source_ip="127.0.0.1"
    )
    service = app.extensions["inktime_batch_analysis_service"]
    providers = app.extensions["inktime_provider_repository"]
    provider_service = app.extensions["inktime_provider_service"]
    providers.save(
        {
            "id": "fake-batch",
            "name": "Fake Batch",
            "base_url": "https://fake.invalid/v1",
            "enabled": True,
            "supports_batch": True,
            "supports_json_schema": True,
        },
        "tester",
    )
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            "INSERT INTO model_pricing(provider_id,model,input_per_million,cached_input_per_million,output_per_million) VALUES (?,?,?,?,?)",
            ("fake-batch", "gpt-5.6-luna", 0.2, 0.02, 1.2),
        )
    providers.list = lambda: [
        {"id": "fake-batch", "name": "Fake Batch", "enabled": 1, "supports_batch": 1, "priority": 1}
    ]
    provider_config = providers.get("fake-batch", include_secret=True)
    provider_snapshot = [
        {
            "provider_id": "fake-batch",
            "display_name": "Fake Batch",
            "priority": 1,
            "config_revision": provider_service.config_revision(provider_config),
        }
    ]
    provider_service.route_snapshot = lambda: provider_snapshot
    provider_service.usable_route_snapshot = lambda: provider_snapshot
    provider_service.build_router = lambda *args, **kwargs: fake
    return service


@pytest.mark.parametrize("mode", ["disabled", "local_only"])
def test_batch_disabled_modes_reject_before_preparation_or_network(app, monkeypatch, mode):
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    app.extensions["inktime_settings_repository"].update(
        "analysis.execution_mode", mode, changed_by="test", source_ip="127.0.0.1"
    )
    monkeypatch.setattr(service, "_plan", lambda: pytest.fail("must reject before plan or DB writes"))
    with pytest.raises(BatchLifecycleError) as error:
        service.submit()
    assert error.value.code == "BATCH-EXECUTION-MODE"
    assert fake.batch_counter == 0
    assert fake.custom_ids == []
    assert service.batches.list(limit=100) == []


@pytest.mark.parametrize("mode", ["local_with_manual_ai", "automatic_ai"])
def test_batch_allowed_modes_submit_once(app, tmp_path, mode):
    _prepare_photos(app, tmp_path, count=1)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    app.extensions["inktime_settings_repository"].update(
        "analysis.execution_mode", mode, changed_by="test", source_ip="127.0.0.1"
    )
    result = service.submit(scope="sample", sample_count=1)
    assert len(result["batch_ids"]) == 1
    assert fake.batch_counter == 1


def test_manual_selection_above_sqlite_variable_limit_preserves_scope_and_order(app, tmp_path, monkeypatch):
    photo_ids = _seed_candidate_metadata(app, tmp_path, 260)
    service = _wire_fake(app, FakeBatchProvider())
    plan, analysis_fp, model = service._plan()
    selected = photo_ids[::3] + photo_ids[1::3]
    requested = [f"not-present-{index:05d}" for index in range(40_000)] + list(reversed(selected)) + selected[:20]
    connect = service.database.connect

    def bounded_variables(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32_766)
        return connection

    monkeypatch.setattr(service.database, "connect", bounded_variables)
    candidates, skipped, _ = service._candidate_rows(
        scope="manual_selection", analysis_fingerprint=analysis_fp, provider_id="fake-batch", model=model,
        plan=plan, photo_ids=requested, sample_count=100,
    )
    expected = sorted(selected, key=lambda photo_id: (-(int(photo_id.rsplit("-", 1)[-1]) % 3), photo_id))
    assert [item["photo"]["id"] for item in candidates] == expected
    assert skipped["sha_duplicates"] == 0


@pytest.mark.parametrize("boundary", ["prepared", "uploaded"])
def test_batch_mode_changed_by_other_process_blocks_next_paid_side_effect(app, tmp_path, monkeypatch, boundary):
    _prepare_photos(app, tmp_path, count=1)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    settings = app.extensions["inktime_settings_repository"]
    settings.get_many(["analysis.execution_mode", "analysis.ai_mode", "analysis.prefilter_enabled"])

    def disable_without_invalidating_local_cache():
        with app.extensions["inktime_database"].transaction() as connection:
            connection.execute(
                "UPDATE settings SET value_json=? WHERE key='analysis.execution_mode'", ('"disabled"',)
            )

    if boundary == "prepared":
        original = service._prepare_shards

        def prepare_then_disable(*args, **kwargs):
            result = original(*args, **kwargs)
            disable_without_invalidating_local_cache()
            return result

        monkeypatch.setattr(service, "_prepare_shards", prepare_then_disable)
    else:
        original_upload = fake.upload_batch_file

        def upload_then_disable(path):
            result = original_upload(path)
            disable_without_invalidating_local_cache()
            return result

        monkeypatch.setattr(fake, "upload_batch_file", upload_then_disable)
    result = service.submit(scope="sample", sample_count=1)
    assert result["batch_ids"] == []
    assert result["submission_status"] == "needs_attention"
    assert result["not_submitted_batch_ids"] == result["prepared_batch_ids"]
    assert fake.batch_counter == 0
    batch = service.batches.get(result["prepared_batch_ids"][0])
    assert batch["last_error_code"] == "BATCH-EXECUTION-MODE"
    if boundary == "prepared":
        assert fake.custom_ids == []
    else:
        assert batch["input_file_id"] == "file-input"
        assert batch["status"] == "cleanup_pending"


def test_batch_disabled_mode_still_imports_and_cleans_submitted_results(app, tmp_path):
    _prepare_photos(app, tmp_path, count=1)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    result = service.submit(scope="sample", sample_count=1)
    app.extensions["inktime_settings_repository"].update(
        "analysis.execution_mode", "disabled", changed_by="test", source_ip="127.0.0.1"
    )
    batch_id = result["batch_ids"][0]
    assert service.poll_due(limit=10)["polled"] == 1
    service.import_batch(batch_id)
    assert fake.batch_counter == 1
    assert fake.downloads == 1
    assert "file-input" in fake.deleted
    assert "file-output" in fake.deleted


@pytest.mark.parametrize("estimated,actual", [(1.0, None), (None, None), (None, 0.0), (1.0, 0.75)])
def test_batch_served_model_controls_receipt_and_unknown_cost_display(app, tmp_path, monkeypatch, estimated, actual):
    _prepare_photos(app, tmp_path, count=1)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    batch_id = service.submit(scope="sample", sample_count=1)["batch_ids"][0]
    requested = service.batches.get(batch_id)["model"]
    original_download = fake.download_file_content

    def download_with_served_model(file_id, destination):
        path = original_download(file_id, destination)
        lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        for line in lines:
            body = line["response"]["body"]
            body["model"] = "served-model"
            if actual is not None:
                body["usage"]["cost"] = actual
        path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
        return path

    estimated_models = []

    def estimate(model, usage):
        estimated_models.append(model)
        return estimated if model == "served-model" else 0.1

    monkeypatch.setattr(fake, "download_file_content", download_with_served_model)
    monkeypatch.setattr(fake, "estimate_batch_cost", estimate)
    service.poll_due(limit=10)
    assert service.import_batch(batch_id)["success"] == 1
    with service.database.session() as connection:
        receipt = connection.execute("SELECT * FROM api_usage WHERE batch_id=?", (batch_id,)).fetchone()
    assert receipt["model"] == "served-model"
    assert receipt["estimated_cost"] == estimated
    assert receipt["actual_cost"] == actual
    assert requested not in estimated_models
    detail = service.get_detail(batch_id)
    known = actual if actual is not None else estimated
    assert detail["cost_complete"] is (known is not None)
    assert detail["average_cost"] == known
    assert detail["per_thousand_cost"] == (known * 1000 if known is not None else None)
    assert detail["items"][0]["display_cost"] == known
    assert detail["unknown_cost_items"] == int(known is None)


@pytest.mark.parametrize("blocker", [None, "missing", "unknown"])
def test_batch_repricing_settles_terminal_reserve_only_after_complete_evidence(app, tmp_path, monkeypatch, blocker):
    _prepare_photos(app, tmp_path, count=2)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    batch_id = service.submit(scope="sample", sample_count=2)["batch_ids"][0]
    monkeypatch.setattr(fake, "estimate_batch_cost", lambda model, usage: None)
    service.poll_due(limit=10)
    service.import_batch(batch_id)
    batch = service.batches.get(batch_id)
    first = service.batches.items(batch_id)[0]
    if blocker == "missing":
        service.batches.update_item(first["id"], status="retry_pending")
    elif blocker == "unknown":
        with service.database.transaction() as connection:
            connection.execute("UPDATE api_usage SET usage_complete=0 WHERE batch_item_id=?", (first["id"],))
    provider_repository = app.extensions["inktime_provider_repository"]
    provider_repository.save_pricing(batch["provider_id"], {
        "model": batch["model"], "input_per_million": 10.0,
        "cached_input_per_million": 1.0, "output_per_million": 20.0,
        "batch_multiplier": 0.5, "enabled": True,
    })
    with service.database.session() as connection:
        state = connection.execute("SELECT state FROM budget_reservations WHERE id=?", ("batch:" + batch_id,)).fetchone()[0]
    assert state == ("released" if blocker is None else "active")
    detail = service.get_detail(batch_id)
    assert detail["cost_complete"] is (blocker != "unknown")
    if blocker != "unknown":
        assert detail["known_cost"] == pytest.approx(0.0014)
        assert service.batches.get(batch_id)["actual_cost"] == pytest.approx(0.0014)
    assert service.batches.settle_terminal_costs(batch_id=batch_id) == 0
    service._finish(batch_id)
    assert service.batches.get(batch_id)["status"] == "completed"


def _archive_cleanup_results(app, batch_id):
    from inktime.app.repositories.batch_result_staging import BatchResultStore

    with BatchResultStore(app.extensions["inktime_database"], batch_id) as records:
        for name in ("file-output", "file-error"):
            records.save_raw(b'{"custom_id":"cleanup-fixture"}', source_file=name, line_number=1)
            records.mark_file_complete(name, 1)


def _prepare_terminal_import_case(app, tmp_path, status: str, cleanup_status: str, *, remote_files: bool):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    batch_id = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")[
        "batch_ids"
    ][0]
    remote_status = {
        "completed": "completed",
        "completed_with_errors": "completed",
        "failed": "failed",
        "cancelled": "cancelled",
        "expired": "expired",
    }[status]
    changes = {
        "status": status,
        "remote_status": remote_status,
        "completed_at": "2026-08-02T00:00:00+00:00",
        "cleanup_status": cleanup_status,
        "cleanup_final_action": "none",
    }
    if remote_files:
        _archive_cleanup_results(app, batch_id)
        changes.update(
            {
                "input_file_id": "file-input",
                "output_file_id": "file-output",
                "error_file_id": "file-error",
                "input_file_deleted": 0,
                "output_file_deleted": 0,
                "error_file_deleted": 0,
            }
        )
    else:
        changes.update(
            {
                "input_file_id": None,
                "output_file_id": None,
                "error_file_id": None,
                "remote_batch_id": None,
            }
        )
    repository.update_batch(batch_id, **changes)
    return service, fake, repository, batch_id


def _insert_batch(app, batch_id: str, status: str, *, created_at: str = "2000-01-01T00:00:00+00:00"):
    now = created_at
    with app.extensions["inktime_database"].transaction() as connection:
        connection.execute(
            """
            INSERT INTO analysis_batches(
                id,model,endpoint,analysis_fingerprint,status,remote_batch_id,
                created_at,updated_at,phase_started_at,last_polled_at
            ) VALUES (?,?,?,?,?,?,?,?,?,NULL)
            """,
            (
                batch_id,
                "gpt-5.6-luna",
                "/v1/chat/completions",
                f"fp-{batch_id}",
                status,
                "remote-live" if status == "in_progress" else None,
                now,
                now,
                now,
            ),
        )


def _future_lease() -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()


def test_stream_jsonl_shards_use_actual_bytes_and_release_large_lines(tmp_path):
    items = [{"id": str(index)} for index in range(5)]
    shards = stream_jsonl_shards(
        tmp_path / "batch",
        items,
        lambda item: (item["id"] * 40).encode("utf-8") + b"\n",
        max_items=500,
        max_bytes=100,
    )
    assert len(shards) == 3
    assert [shard["items_count"] for shard in shards] == [2, 2, 1]
    assert all(Path(shard["path"]).stat().st_mode & 0o777 == 0o600 for shard in shards)


def test_stream_jsonl_shards_reject_single_item_over_limit(tmp_path):
    try:
        stream_jsonl_shards(
            tmp_path / "batch",
            [{"id": "one"}],
            lambda _item: b"x" * 101,
            max_bytes=100,
        )
    except BatchLifecycleError as exc:
        assert exc.code == "BATCH-INPUT-TOO-LARGE"
    else:
        raise AssertionError("single oversized JSONL line must fail closed")


def test_stream_jsonl_shards_split_at_500_requests(tmp_path):
    items = [{"id": str(index)} for index in range(501)]
    shards = stream_jsonl_shards(
        tmp_path / "batch",
        items,
        lambda item: (json.dumps({"id": item["id"]}) + "\n").encode("utf-8"),
        max_items=500,
        max_bytes=150 * 1024 * 1024,
    )
    assert [shard["items_count"] for shard in shards] == [500, 1]


def test_scheduler_poll_excludes_unknown_holds_from_bounded_oldest_first_queue(app, monkeypatch):
    fake = CountingBatchProvider()
    service = _wire_fake(app, fake)
    repository = service.batches
    for index in range(25):
        _insert_batch(
            app,
            f"unknown-{index:02d}",
            "submission_unknown",
            created_at=f"2026-08-01T00:10:{index:02d}+00:00",
        )
    _insert_batch(app, "old-in-progress", "in_progress")
    _insert_batch(app, "old-cleanup", "cleanup_pending")
    fake.retrieve_batch = lambda batch_id: {
        "id": "remote-live",
        "status": "in_progress",
        "request_counts": {"total": 0, "completed": 0, "failed": 0},
    }
    monkeypatch.setattr(service, "_result_download_provider", lambda _provider_id, _plan: fake)
    enqueued: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        service,
        "_enqueue_import",
        lambda batch_id, cleanup_only=False: enqueued.append((batch_id, cleanup_only)) or "maintenance",
    )
    result = service.poll_due(limit=20)
    assert result == {"polled": 1, "enqueued": 1}
    assert ("old-cleanup", True) in enqueued
    assert fake.create_calls == 0
    assert fake.upload_calls == 0
    assert len(repository.list_operator_holds(limit=100)) == 25
    assert all(
        row["status"] not in {"upload_unknown", "submission_unknown"}
        for row in repository.list_pollable_due(limit=20)
    )

    # A later tick may revisit the live rows, but the unknown queue can never
    # displace them or trigger either external side effect.
    service.poll_due(limit=20)
    assert fake.create_calls == 0
    assert fake.upload_calls == 0


def test_concurrent_schedulers_claim_one_poll_side_effect(app, monkeypatch):
    _insert_batch(app, "concurrent-poll", "in_progress")
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    fake = CountingBatchProvider()
    service = _wire_fake(app, fake)
    poll_calls = {"count": 0}
    poll_lock = threading.Lock()

    def retrieve(_batch_id):
        with poll_lock:
            poll_calls["count"] += 1
        return {
            "id": "remote-live",
            "status": "in_progress",
            "request_counts": {"total": 0, "completed": 0, "failed": 0},
        }

    fake.retrieve_batch = retrieve
    monkeypatch.setattr(service, "_result_download_provider", lambda _provider_id, _plan: fake)
    original_claim = service.batches.claim_poll
    claims = []
    claim_barrier = threading.Barrier(2)

    def synchronized_claim(*args, **kwargs):
        claim_barrier.wait(timeout=5)
        result = original_claim(*args, **kwargs)
        with poll_lock:
            claims.append((args[3], result))
        return result

    monkeypatch.setattr(service.batches, "claim_poll", synchronized_claim)
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _value: service.poll_due(limit=1), range(2)))

    assert len(claims) == 2 and claims[0][0] == claims[1][0]
    assert sum(success for _, success in claims) == 1
    assert sum(result["polled"] for result in results) == 1
    assert poll_calls["count"] == 1
    assert dict(repository.get("concurrent-poll"))["status"] == "in_progress"


def test_poll_due_isolates_provider_creation_failure_per_iteration(app, monkeypatch):
    _insert_batch(app, "poll-provider-fails", "in_progress", created_at="2000-01-01T00:00:00+00:00")
    _insert_batch(app, "poll-provider-succeeds", "validating", created_at="2000-01-01T00:00:01+00:00")
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    repository.update_batch("poll-provider-succeeds", status="in_progress", remote_batch_id="remote-live-2")
    fake = CountingBatchProvider()
    service = _wire_fake(app, fake)
    fake.retrieve_batch = lambda batch_id: {
        "id": "remote-live" if batch_id == "remote-live" else "remote-live-2",
        "status": "in_progress",
        "request_counts": {"total": 0, "completed": 0, "failed": 0},
    }
    attempts = {"count": 0}

    def build_provider(_provider_id, _plan):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise BatchLifecycleError("injected poll provider failure", "BATCH-POLL-PROVIDER-001")
        return fake

    monkeypatch.setattr(service, "_result_download_provider", build_provider)
    result = service.poll_due(limit=2)
    assert result == {"polled": 1, "enqueued": 0}
    assert attempts["count"] == 2
    assert dict(repository.get("poll-provider-fails"))["last_error_code"] == "BATCH-POLL-PROVIDER-001"


def test_local_job_start_failure_releases_reservation_and_can_resubmit(app, tmp_path):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    original_start = service.job_service.start

    def fail_start(_job_id):
        raise RuntimeError("injected job start failure")

    service.job_service.start = fail_start
    with pytest.raises(RuntimeError):
        service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")
    service.job_service.start = original_start
    failed_batches = repository.list(statuses={"failed"}, limit=10)
    assert failed_batches
    failed = failed_batches[0]
    assert failed["cleanup_status"] == "not_required"
    assert all(item["status"] == "failed" for item in repository.items(str(failed["id"])))
    with app.extensions["inktime_database"].session() as connection:
        job = connection.execute("SELECT * FROM jobs WHERE id=?", (failed["job_id"],)).fetchone()
        assert job["status"] == "failed"
        assert job["completed_at"] is not None
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM job_items WHERE job_id=? AND status IN ('pending','running','retrying')",
                (failed["job_id"],),
            ).fetchone()[0]
            == 0
        )
    resubmitted = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")
    assert resubmitted["batch_ids"]


def test_provider_creation_failure_releases_prepared_batch_and_can_resubmit(app, tmp_path, monkeypatch):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    original_provider = service._provider

    def fail_provider(*_args, **_kwargs):
        raise BatchLifecycleError("injected provider creation failure", "BATCH-PROVIDER-FAIL")

    monkeypatch.setattr(service, "_provider", fail_provider)
    with pytest.raises(BatchLifecycleError) as raised:
        service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")
    assert raised.value.code == "BATCH-PROVIDER-FAIL"
    failed = repository.list(statuses={"failed"}, limit=10)[0]
    assert failed["last_error_code"] == "BATCH-PROVIDER-FAIL"
    assert failed["cleanup_status"] == "not_required"
    assert all(item["status"] == "failed" for item in repository.items(str(failed["id"])))
    with app.extensions["inktime_database"].session() as connection:
        assert (
            connection.execute("SELECT status FROM jobs WHERE id=?", (failed["job_id"],)).fetchone()[0]
            == "failed"
        )
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM analysis_batch_items WHERE status IN ('pending','submitted','upload_unknown','submission_unknown')"
            ).fetchone()[0]
            == 0
        )
    monkeypatch.setattr(service, "_provider", original_provider)
    assert service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")["batch_ids"]


def test_jsonl_preparation_failure_fails_all_local_shards_and_can_resubmit(app, tmp_path, monkeypatch):
    photo_ids = _prepare_photos(app, tmp_path, count=2)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])

    def fail_stream(*_args, **_kwargs):
        raise BatchLifecycleError("injected JSONL encoding failure", "BATCH-INPUT-ENCODE")

    monkeypatch.setattr(batch_analysis_module, "stream_jsonl_shards", fail_stream)
    with pytest.raises(BatchLifecycleError) as raised:
        service.submit(scope="manual_selection", photo_ids=photo_ids, created_by="tester")
    assert raised.value.code == "BATCH-INPUT-ENCODE"
    batches = repository.list(statuses={"failed"}, limit=20)
    assert batches
    for batch in batches:
        assert all(item["status"] == "failed" for item in repository.items(str(batch["id"])))
        assert batch["cleanup_status"] == "not_required"
    with app.extensions["inktime_database"].session() as connection:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM analysis_batch_items WHERE status IN ('pending','submitted','upload_unknown','submission_unknown')"
            ).fetchone()[0]
            == 0
        )
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE status IN ('pending','running','retrying') AND kind='analysis_batch'"
            ).fetchone()[0]
            == 0
        )
    monkeypatch.undo()
    resubmitted = service.submit(scope="manual_selection", photo_ids=photo_ids, created_by="tester")
    assert resubmitted["batch_ids"]


def test_child_shard_creation_failure_fails_parent_and_releases_all_items(app, tmp_path, monkeypatch):
    photo_ids = _prepare_photos(app, tmp_path, count=2)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    monkeypatch.setattr(service, "_batch_limits", lambda: (1, 150 * 1024 * 1024))
    assert service._batch_limits()[0] == 1
    assert service.estimate(scope="manual_selection", photo_ids=photo_ids)["candidate_count"] == 2
    original_stream = batch_analysis_module.stream_jsonl_shards
    observed_shards: list[int] = []

    def observe_stream(*args, **kwargs):
        result = original_stream(*args, **kwargs)
        observed_shards.append(len(result))
        return result

    monkeypatch.setattr(batch_analysis_module, "stream_jsonl_shards", observe_stream)

    child_calls = []

    def fail_child(*_args, **_kwargs):
        child_calls.append(True)
        raise BatchLifecycleError("injected child creation failure", "BATCH-CHILD-001")

    monkeypatch.setattr(service.batches, "create_child_batch", fail_child)
    with pytest.raises(BatchLifecycleError) as raised:
        service.submit(scope="manual_selection", photo_ids=photo_ids, created_by="tester")
    assert observed_shards == [2]
    assert child_calls
    assert raised.value.code == "BATCH-CHILD-001"
    failed = repository.list(statuses={"failed"}, limit=10)
    assert failed
    job_id = str(failed[0]["job_id"])
    assert all(
        item["status"] == "failed"
        for batch in repository.list_for_job(job_id)
        for item in repository.items(str(batch["id"]))
    )
    # Even failed preparation retains exact inputs under the permanent policy.
    retained = list(service.batch_root.glob("*/**/input.jsonl"))
    assert len(retained) == 2
    assert all(path.read_text(encoding="utf-8").strip() for path in retained)


@pytest.mark.parametrize(
    "field",
    ["filename", "purpose", "bytes", "provider_id"],
)
def test_upload_unknown_file_recovery_validates_metadata_without_second_upload(app, tmp_path, field):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = UploadUnknownFakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    submitted = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")
    batch_id = submitted["prepared_batch_ids"][0]
    before = dict(repository.get(batch_id))
    expected = {
        "id": fake.file_id,
        "purpose": "batch",
        "filename": fake.remote_filename,
        "bytes": fake.input_bytes,
        "provider_id": "fake-batch",
    }
    expected[field] = {
        "filename": "other.jsonl",
        "purpose": "fine-tune",
        "bytes": fake.input_bytes + 1,
        "provider_id": "other-provider",
    }[field]
    fake.file_metadata = expected
    with pytest.raises(BatchLifecycleError):
        service.recover_uploaded_file(batch_id, fake.file_id)
    assert dict(repository.get(batch_id)) == before
    assert fake.upload_calls == 1
    assert fake.deleted == []


def test_upload_unknown_recovery_then_submission_never_reuploads_file(app, tmp_path):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = UploadUnknownFakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    batch_id = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")[
        "prepared_batch_ids"
    ][0]
    with pytest.raises(BatchLifecycleError):
        service.abandon(batch_id, confirmed_no_remote=True)
    recovered = service.recover_uploaded_file(batch_id, fake.file_id)
    assert recovered["status"] == "uploaded"
    service.poll_due(limit=20)
    current = dict(repository.get(batch_id))
    assert current["status"] == "validating"
    assert current["input_file_id"] == fake.file_id
    assert fake.upload_calls == 1
    assert fake.create_calls == 1


@pytest.mark.parametrize("deleted,uncertain", [(1, 0), (0, 1)])
def test_reopened_batch_cannot_reactivate_a_deleted_or_uncertain_input(app, tmp_path, deleted, uncertain):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = UploadUnknownFakeBatchProvider()
    service = _wire_fake(app, fake)
    batch_id = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")[
        "prepared_batch_ids"
    ][0]
    database = app.extensions["inktime_database"]
    with database.transaction() as connection:
        connection.execute(
            "UPDATE analysis_batches SET input_file_id=?,input_file_deleted=?,input_file_delete_unknown=? WHERE id=?",
            (fake.file_id, deleted, uncertain, batch_id),
        )
    repository = AnalysisBatchRepository(database)
    assert not repository.recover_uploaded_file(batch_id, fake.file_id)
    # Even an inconsistent legacy status cannot turn a deletion record into
    # permission to re-upload or create another remote Batch.
    with database.transaction() as connection:
        connection.execute("UPDATE analysis_batches SET status='uploaded',side_effect_lease_until=NULL WHERE id=?", (batch_id,))
    assert not repository.reset_expired_input(batch_id, fake.file_id)
    assert not repository.claim_submission(batch_id, "worker", "attempt", "2099-01-01")
    assert repository.get(batch_id)["input_file_id"] == fake.file_id
    assert fake.upload_calls == 1 and fake.create_calls == 0


def test_upload_unknown_abandon_requires_delete_evidence_and_releases_reservation(app, tmp_path):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = UploadUnknownFakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    batch_id = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")[
        "prepared_batch_ids"
    ][0]
    fake.delete_remote_file = lambda _file_id: (_ for _ in ()).throw(
        ProviderHTTPError("already deleted", "BATCH-FILE-NOT-FOUND", http_status=404)
    )
    abandoned = service.abandon(
        batch_id,
        confirmed_no_remote=True,
        remote_file_id=fake.file_id,
    )
    assert abandoned["remote_file_deleted"] is True
    current = dict(repository.get(batch_id))
    assert current["status"] == "failed"
    assert current["cleanup_status"] == "completed"
    assert current["input_file_id"] == fake.file_id
    assert current["input_file_deleted"] == 1
    assert all(item["status"] == "failed" for item in repository.items(batch_id))

    def successful_upload(path: Path, *, remote_filename: str | None = None) -> str:
        fake.custom_ids = [
            json.loads(line)["custom_id"] for line in path.read_text(encoding="utf-8").splitlines()
        ]
        return "file-after-abandon"

    fake.upload_batch_file = successful_upload
    assert service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")["batch_ids"]


def test_batch_privacy_candidate_excludes_never_upload(app, tmp_path):
    photo_ids = _prepare_photos(app, tmp_path, count=2)
    with app.extensions["inktime_database"].session() as connection:
        connection.execute("UPDATE photos SET never_upload=1 WHERE id=?", (photo_ids[0],))
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    estimate = service.estimate(scope="all_eligible_missing_analysis")
    assert estimate["candidate_count"] == 1
    assert estimate["never_upload_excluded"] == 1


def test_fake_batch_imports_unordered_results_once(app, tmp_path):
    photo_ids = _prepare_photos(app, tmp_path)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)

    submitted = service.submit(scope="sample", sample_count=100, created_by="tester")
    assert len(submitted["batch_ids"]) == 1
    batch_id = submitted["batch_ids"][0]
    assert fake.custom_ids
    first = service.poll_due(limit=10)
    assert first["polled"] == 1
    before_ingest = dict(service.batches.get(batch_id))
    shard = sha256(batch_id.encode()).hexdigest()[:3]
    with service.database.operation_lock("batch-ingest-" + shard):
        with pytest.raises(ValueError, match="匯入仍由其他執行者持有"):
            service.import_batch(batch_id)
    assert dict(service.batches.get(batch_id)) == before_ingest

    result = service.import_batch(batch_id)
    assert result["success"] == len(photo_ids)
    detail = service.get_detail(batch_id)
    assert detail["status"] == "completed"
    assert detail["imported_items"] == len(photo_ids)
    assert detail["missing_items"] == 0
    assert set(fake.deleted) == {"file-input", "file-output"}

    # Replaying the same Output File is safe: imported items, usage and the
    # analysis-batch unique index prevent duplicate durable results.
    service.import_batch(batch_id)
    with app.extensions["inktime_database"].session() as connection:
        analysis_count = int(
            connection.execute(
                "SELECT COUNT(*) FROM photo_analysis WHERE analysis_source='analysis_batch'"
            ).fetchone()[0]
        )
        usage_count = int(
            connection.execute("SELECT COUNT(*) FROM api_usage WHERE processing_mode='batch'").fetchone()[0]
        )
    assert analysis_count == len(photo_ids)
    assert usage_count == len(photo_ids)


def test_one_unreadable_source_defers_only_that_paid_result(app, tmp_path, monkeypatch):
    photo_ids = _prepare_photos(app, tmp_path, count=4)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    batch_id = service.submit(scope="sample", sample_count=4, created_by="tester")["batch_ids"][0]
    service.poll_due()
    current_sha = service._current_content_sha
    monkeypatch.setattr(service, "_current_content_sha",
                        lambda photo: None if photo["id"] == photo_ids[0] else current_sha(photo))
    result = service.import_batch(batch_id)
    assert result["success"] == 3 and result["deferred"] == 1
    assert fake.deleted == []
    assert service.batches.get(batch_id)["status"] == "import_pending"
    held = next(item for item in service.batches.items(batch_id) if item["photo_id"] == photo_ids[0])
    assert held["error_code"] == "BATCH-IMPORT-DEFERRED"
    monkeypatch.setattr(service, "_current_content_sha", current_sha)
    service.import_batch(batch_id)
    service.import_batch(batch_id)
    assert service.get_detail(batch_id)["imported_items"] == 4
    assert fake.batch_counter == 1
    with service.database.session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM api_usage WHERE batch_id=?", (batch_id,)).fetchone()[0] == 4


def test_import_failure_cleans_staging_but_preserves_receipt_and_incremental_cost(app, tmp_path, monkeypatch):
    _prepare_photos(app, tmp_path, count=1)
    service = _wire_fake(app, FakeBatchProvider())
    batch_id = service.submit(scope="sample", sample_count=1, created_by="tester")["batch_ids"][0]
    service.poll_due(limit=10)
    import_success = service._import_success

    def fail(*args, **kwargs):
        raise RuntimeError("synthetic import crash")

    monkeypatch.setattr(service, "_import_success", fail)
    with pytest.raises(RuntimeError, match="synthetic import crash"):
        service.import_batch(batch_id)
    database = app.extensions["inktime_database"]
    with database.session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM batch_result_staging WHERE batch_id=?", (batch_id,)).fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM batch_result_raw WHERE batch_id=?", (batch_id,)).fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM api_usage WHERE batch_id=?", (batch_id,)).fetchone()[0] == 1
    monkeypatch.setattr(service, "_import_success", import_success)
    service.import_batch(batch_id)
    service.import_batch(batch_id)
    with database.session() as connection:
        receipt = connection.execute("SELECT job_id,COALESCE(actual_cost,estimated_cost) AS cost FROM api_usage WHERE batch_id=?", (batch_id,)).fetchall()
        assert len(receipt) == 1
        assert connection.execute("SELECT spent FROM jobs WHERE id=?", (receipt[0]["job_id"],)).fetchone()[0] == pytest.approx(receipt[0]["cost"])


@pytest.mark.parametrize("landmark,expected_label", [
    ({"name": "臺北101", "confidence": 0.98}, "臺北101"),
    ({"name": "猜測建築", "confidence": 0.6}, ""),
    ({"name": "無效信心", "confidence": "high"}, None),
])
def test_batch_landmarks_survive_import_duplicates_and_cache_without_resend(app, tmp_path, landmark, expected_label):
    photo_ids = _prepare_photos(app, tmp_path, count=2)
    photos = app.extensions["inktime_photo_repository"]
    first, second = (photos.get_with_path(photo_id) for photo_id in photo_ids)
    (Path(second["root_path"]) / second["relative_path"]).write_bytes(
        (Path(first["root_path"]) / first["relative_path"]).read_bytes()
    )
    database = app.extensions["inktime_database"]
    with database.session() as connection:
        connection.execute("UPDATE photos SET sha256=? WHERE id=?", (first["sha256"], second["id"]))
    fake = FakeBatchProvider()
    fake.result["landmark"] = landmark
    service = _wire_fake(app, fake)
    batch_id = service.submit(scope="sample", sample_count=2, created_by="tester")["batch_ids"][0]
    service.poll_due(limit=10)
    imported = service.import_batch(batch_id)
    assert imported["success"] == 1
    locations = app.extensions["inktime_location_enrichment_service"].repository

    def assert_places():
        for photo_id in photo_ids:
            place = locations.get(photos.get_with_path(photo_id))
            if expected_label is None:
                assert place is None
            else:
                assert place.display_label == expected_label
                assert place.landmark == landmark["name"]

    assert_places()
    service.import_batch(batch_id)
    with database.session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM api_usage").fetchone()[0] == 1
        connection.execute("DELETE FROM photo_analysis")
        connection.execute("DELETE FROM photo_locations")
    cached = service.submit(scope="sample", sample_count=2, created_by="tester")
    assert cached["batch_ids"] == []
    assert fake.batch_counter == 1
    assert_places()


def test_batch_shard_rejects_photo_already_at_its_cap_before_upload(app, tmp_path):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = CountingBatchProvider()
    service = _wire_fake(app, fake)
    service.settings.update("budget.photo_max", 0.1, changed_by="test", source_ip="local")
    service.budgets.reserve("preexisting", .1, photo_id=photo_id)
    result = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")
    assert not result["batch_ids"]
    assert fake.upload_calls == fake.create_calls == 0
    assert service.batches.get(result["prepared_batch_ids"][0])["last_error_code"] == "BUDGET-002"
    assert service.budgets.snapshot(photo_id=photo_id)["photo_effective"] == pytest.approx(.1)


@pytest.mark.parametrize("factor", [0.5, 1.0, 2.0, 10000.0])
def test_batch_requotes_between_upload_and_create(app, tmp_path, monkeypatch, factor):
    _prepare_photos(app, tmp_path, count=1)
    fake = CountingBatchProvider()
    service = _wire_fake(app, fake)
    service.settings.update("budget.photo_max", 0.1, changed_by="test", source_ip="local")
    upload = fake.upload_batch_file
    reserved = []

    def change_price(path, **kwargs):
        with service.database.transaction() as connection:
            reserved.append(connection.execute("SELECT amount FROM budget_reservations WHERE state='active'").fetchone()[0])
            connection.execute("UPDATE model_pricing SET input_per_million=input_per_million*?,"
                               "output_per_million=output_per_million*? WHERE provider_id='fake-batch'", (factor, factor))
        return upload(path, **kwargs)

    monkeypatch.setattr(fake, "upload_batch_file", change_price)
    result = service.submit(scope="sample", sample_count=1, created_by="tester")
    assert fake.upload_calls == 1 and reserved[0] > 0
    with service.database.session() as connection:
        active = connection.execute("SELECT amount FROM budget_reservations WHERE state='active'").fetchall()
    if factor == 10000.0:
        assert not result["batch_ids"] and fake.create_calls == 0 and not active
        assert service.batches.get(result["prepared_batch_ids"][0])["last_error_code"] == "BUDGET-002"
    else:
        assert len(result["batch_ids"]) == fake.create_calls == len(active) == 1
        assert active[0][0] == pytest.approx(reserved[0] * factor)


def test_batch_submission_obeys_global_daily_reservations(app, tmp_path):
    _prepare_photos(app, tmp_path, count=1)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    service.settings.update_many({"budget.daily_stop": 0.001}, changed_by="test", source_ip="127.0.0.1")
    result = service.submit(scope="sample", sample_count=1, created_by="tester")
    assert result["batch_ids"] == []
    assert fake.batch_counter == 0
    assert service.batches.get(result["prepared_batch_ids"][0])["last_error_code"] == "BUDGET-002"


def test_batch_cache_only_submit_finalizes_photo_without_new_remote_batch(app, tmp_path):
    photo_ids = _prepare_photos(app, tmp_path, count=1)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    batch_id = service.submit(scope="sample", sample_count=1, created_by="tester")["batch_ids"][0]
    service.poll_due(limit=10)
    service.import_batch(batch_id)
    with app.extensions["inktime_database"].session() as connection:
        connection.execute("DELETE FROM photo_analysis WHERE photo_id=?", (photo_ids[0],))
    batches_before = fake.batch_counter
    result = service.submit(scope="sample", sample_count=1, created_by="tester")
    assert result["batch_ids"] == []
    assert result["cache_hits"] == 1
    assert fake.batch_counter == batches_before
    with app.extensions["inktime_database"].session() as connection:
        row = connection.execute("SELECT analysis_source FROM photo_analysis WHERE photo_id=?", (photo_ids[0],)).fetchone()
        assert row[0] == "cache"


def test_batch_result_finalizes_same_sha_duplicates(app, tmp_path):
    photo_ids = _prepare_photos(app, tmp_path, count=2)
    photos = app.extensions["inktime_photo_repository"]
    first, second = (photos.get_with_path(photo_id) for photo_id in photo_ids)
    first_path = Path(first["root_path"]) / first["relative_path"]
    second_path = Path(second["root_path"]) / second["relative_path"]
    second_path.write_bytes(first_path.read_bytes())
    with app.extensions["inktime_database"].session() as connection:
        connection.execute("UPDATE photos SET sha256=? WHERE id=?", (first["sha256"], second["id"]))
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    submitted = service.submit(scope="sample", sample_count=2, created_by="tester")
    assert submitted["sha_duplicates"] == 1
    service.poll_due(limit=10)
    service.import_batch(submitted["batch_ids"][0])
    with app.extensions["inktime_database"].session() as connection:
        assert connection.execute("SELECT COUNT(DISTINCT photo_id) FROM photo_analysis").fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM api_usage").fetchone()[0] == 1


@pytest.mark.parametrize("failure", ["schema_invalid", "stale"])
def test_paid_batch_result_is_kept_and_charged_before_validation(app, tmp_path, monkeypatch, failure):
    _prepare_photos(app, tmp_path, count=1)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    batch_id = service.submit(scope="sample", sample_count=1, created_by="tester")["batch_ids"][0]
    if failure == "schema_invalid":
        original_download = fake.download_file_content

        def invalid_download(file_id, destination):
            original_download(file_id, destination)
            line = json.loads(destination.read_text().strip())
            line["response"]["body"]["choices"][0]["message"]["content"] = "invalid JSON"
            destination.write_text(json.dumps(line) + "\n")
            return destination

        monkeypatch.setattr(fake, "download_file_content", invalid_download)
    else:
        with app.extensions["inktime_database"].transaction() as connection:
            connection.execute(
                "UPDATE analysis_batch_items SET analysis_fingerprint='broken-frozen-item' WHERE batch_id=?",
                (batch_id,),
            )
    service.poll_due(limit=10)
    service.import_batch(batch_id)
    service.import_batch(batch_id)
    with app.extensions["inktime_database"].session() as connection:
        rows = connection.execute("SELECT * FROM api_usage WHERE batch_id=?", (batch_id,)).fetchall()
        assert len(rows) == 1
        assert rows[0]["input_tokens"] == 100
        item = connection.execute("SELECT status,raw_response_json FROM analysis_batch_items WHERE batch_id=?", (batch_id,)).fetchone()
        assert item["status"] == failure
        assert item["raw_response_json"]


def test_batch_replays_frozen_result_after_live_settings_change(app, tmp_path, monkeypatch):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    batch_id = service.submit(scope="sample", sample_count=1, created_by="tester")["batch_ids"][0]
    service.poll_due(limit=10)

    def changed_plan(*args, **kwargs):
        raise AssertionError("import must use the frozen plan, even when the live route cannot be built")

    monkeypatch.setattr(service, "_plan", changed_plan)
    assert service.import_batch(batch_id)["success"] == 1
    assert service.import_batch(batch_id)["already_imported"]
    assert fake.batch_counter == 1
    with app.extensions["inktime_database"].session() as connection:
        analysis = connection.execute("SELECT side_caption,analysis_fingerprint FROM photo_analysis WHERE photo_id=?", (photo_id,)).fetchone()
        assert analysis["side_caption"]
        assert analysis["analysis_fingerprint"] == service.batches.get(batch_id)["analysis_fingerprint"]
        assert connection.execute("SELECT COUNT(*) FROM api_usage WHERE batch_id=?", (batch_id,)).fetchone()[0] == 1


def test_batch_reuses_output_saved_before_crash_even_without_a_provider(app, tmp_path, monkeypatch):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    batch_id = service.submit(scope="sample", sample_count=1, created_by="tester")["batch_ids"][0]
    service.poll_due(limit=10)
    batch = service.batches.get(batch_id)
    assert batch["local_output_path"] is None
    fake.download_file_content(str(batch["output_file_id"]), service.batch_root / batch_id / "output.jsonl")

    def no_provider(*args, **kwargs):
        raise ValueError("fixture provider disabled")

    def no_download(*args, **kwargs):
        raise AssertionError("the durable local result is already present")

    monkeypatch.setattr(service, "_provider", no_provider)
    monkeypatch.setattr(service, "_result_download_provider", no_download)
    assert service.import_batch(batch_id)["success"] == 1
    assert fake.batch_counter == 1
    with app.extensions["inktime_database"].session() as connection:
        assert connection.execute("SELECT side_caption FROM photo_analysis WHERE photo_id=?", (photo_id,)).fetchone()[0]


@pytest.mark.parametrize("legacy", [False, True])
def test_batch_replays_archived_lines_after_receipt_checkpoint_and_lost_file(app, tmp_path, monkeypatch, legacy):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    monkeypatch.setattr(service, "_result_download_provider", lambda *args, **kwargs: fake)
    batch_id = service.submit(scope="sample", sample_count=1, created_by="tester")["batch_ids"][0]
    service.poll_due(limit=10)

    def interrupted(*args, **kwargs):
        raise RuntimeError("fixture interrupted after saving the receipt")

    with monkeypatch.context() as interrupted_patch:
        interrupted_patch.setattr(service, "_import_success", interrupted)
        with pytest.raises(RuntimeError, match="fixture interrupted"):
            service.import_batch(batch_id)
    batch = service.batches.get(batch_id)
    Path(batch["local_output_path"]).unlink()
    with service.database.transaction() as connection:
        assert connection.execute("SELECT COUNT(*) FROM batch_result_raw").fetchone()[0] == 1
        if legacy:
            connection.execute("DELETE FROM batch_result_files")

    def no_download(*args, **kwargs):
        raise AssertionError("SQLite already has the original result file")

    monkeypatch.setattr(service, "_result_download_provider", no_download)
    assert service.import_batch(batch_id)["success"] == 1
    with service.database.session() as connection:
        assert connection.execute("SELECT side_caption FROM photo_analysis WHERE photo_id=?", (photo_id,)).fetchone()[0]
        assert connection.execute("SELECT COUNT(*) FROM api_usage WHERE batch_id=?", (batch_id,)).fetchone()[0] == 1
    assert fake.batch_counter == 1


def test_new_batch_reuses_caption_from_old_plan_without_a_paid_operation_row(app, tmp_path):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    result = valid_result()
    service.photos.save_analysis(
        photo_id, None, "single", "legacy-provider", "legacy-model", result, json.dumps(result),
        schema_kind="full", score_kind="semantic", analysis_fingerprint="different-legacy-plan",
    )
    with service.database.session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM billable_operations").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM model_analysis_results").fetchone()[0] == 1
    result = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")
    assert result["cache_hits"] == 1
    assert result["batch_ids"] == []
    assert fake.batch_counter == 0


def test_legacy_stale_batch_caption_can_be_restored_from_sql_without_provider(app, client, tmp_path, monkeypatch):
    from tests.conftest import create_admin, csrf, login

    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    batch_id = service.submit(scope="sample", sample_count=1, created_by="tester")["batch_ids"][0]
    service.poll_due(limit=10)
    original = service._import_success

    def simulate_legacy_rejection(batch, item, line, body, plan, provider):
        service._persist_result_receipt(batch, item, line, body, provider)
        service._mark_item_error(
            item, "BATCH-STALE-ANALYSIS-FINGERPRINT", "old live-plan mismatch", "stale", job_id=batch["job_id"],
        )
        return "stale"

    with monkeypatch.context() as fixture:
        fixture.setattr(service, "_import_success", simulate_legacy_rejection)
        assert service.import_batch(batch_id)["errors"] == 1
    assert service._import_success == original
    assert service.batches.get(batch_id)["status"] == "completed_with_errors"

    create_admin(app)
    login(client)
    detail = client.get(f"/analysis/batches/{batch_id}")
    assert detail.status_code == 200
    assert 'value="import_saved"' in detail.get_data(as_text=True)
    queued = client.post("/analysis/batches/action", data={
        "action": "import_saved", "batch_id": batch_id, "csrf_token": csrf(client),
    })
    assert queued.status_code == 303
    job = app.extensions["inktime_job_repository"].get(queued.location.rsplit("/", 1)[-1])
    assert json.loads(job["settings_json"])["replay_saved"] is True

    def no_provider(*args, **kwargs):
        raise AssertionError("recovery must not contact a provider")

    monkeypatch.setattr(service, "_provider", no_provider)
    monkeypatch.setattr(service, "_result_download_provider", no_provider)
    assert service.import_batch(batch_id, replay_saved=True)["restored"] == 1
    assert service.import_batch(batch_id, replay_saved=True)["restored"] == 0
    assert fake.batch_counter == 1
    repaired_batch = service.batches.get(batch_id)
    assert repaired_batch["imported_items"] == 1 and repaired_batch["stale_items"] == 0
    with app.extensions["inktime_database"].session() as connection:
        assert connection.execute("SELECT side_caption FROM photo_analysis WHERE photo_id=?", (photo_id,)).fetchone()[0]
        assert connection.execute("SELECT COUNT(*) FROM api_usage WHERE batch_id=?", (batch_id,)).fetchone()[0] == 1
        item = connection.execute("SELECT job_item_id,raw_response_json FROM analysis_batch_items WHERE batch_id=?", (batch_id,)).fetchone()
        assert item["raw_response_json"]
        assert connection.execute("SELECT status FROM job_items WHERE id=?", (item["job_item_id"],)).fetchone()[0] == "completed"


def test_batch_cleanup_preserves_files_outside_its_evidence_directory(app, tmp_path):
    service = app.extensions["inktime_batch_analysis_service"]
    service.settings.update("batch.local_retention_days", 1, changed_by="test", source_ip="127.0.0.1")
    fixture_photo = tmp_path / "source.jpg"
    fixture_photo.write_bytes(b"synthetic source photo sentinel")
    local = service.batch_root / "fixture-batch" / "output.jsonl"
    local.parent.mkdir()
    local.write_text("synthetic Batch output")
    service._cleanup_local({
        "id": "fixture-batch", "local_input_path": str(fixture_photo), "local_output_path": str(local),
    }, immediate=True)
    assert fixture_photo.read_bytes() == b"synthetic source photo sentinel"
    assert not local.exists()


def test_batch_details_page_items_without_loading_raw_receipts_for_html(app, client):
    from tests.conftest import create_admin, login

    batch_id = "fixture-paged-batch"
    _insert_batch(app, batch_id, "completed")
    create_admin(app)
    login(client)
    database = app.extensions["inktime_database"]
    receipt = "raw-provider-receipt-marker"
    with database.transaction() as connection:
        connection.execute("UPDATE analysis_batches SET total_items=201,imported_items=201 WHERE id=?", (batch_id,))
        connection.executemany(
            """
            INSERT INTO analysis_batch_items(id,batch_id,custom_id,content_sha256,analysis_fingerprint,
                vision_request_fingerprint,vision_input_spec_json,status,raw_response_json,created_at,updated_at)
            VALUES (?,?,?,'fixture-sha','fixture-plan','fixture-vision','{}','imported',?,'2026-01-01','2026-01-01')
            """,
            [(f"item-{i:03}", batch_id, f"custom-{i:03}", receipt) for i in range(201)],
        )
    service = app.extensions["inktime_batch_analysis_service"]
    web_details = service.get_detail(batch_id, include_raw=False)
    assert len(web_details["items"]) == 200 and web_details["has_more_items"]
    assert "raw_response_json" not in web_details["items"][0]
    first = client.get(f"/analysis/batches/{batch_id}").get_data(as_text=True)
    assert "下一頁" in first and "custom-200" not in first
    response = client.get(f"/api/v1/analysis/batches/{batch_id}?page=2")
    assert response.status_code == 200
    assert response.json["item_page"] == 2 and not response.json["has_more_items"]
    assert response.json["unknown_cost_items"] == 201
    assert [(item["custom_id"], item["raw_response_json"]) for item in response.json["items"]] == [
        ("custom-200", receipt),
    ]


@pytest.mark.parametrize(
    "terminal_status",
    ["completed", "completed_with_errors", "failed", "cancelled", "expired"],
)
@pytest.mark.parametrize("cleanup_status", ["completed", "not_required"])
def test_terminal_import_is_an_idempotent_noop_for_finished_cleanup(
    app, tmp_path, monkeypatch, terminal_status, cleanup_status
):
    service, fake, repository, batch_id = _prepare_terminal_import_case(
        app, tmp_path, terminal_status, cleanup_status, remote_files=False
    )
    batch_before = dict(repository.get(batch_id))
    items_before = [dict(item) for item in repository.items(batch_id)]
    job_id = str(batch_before["job_id"])
    with app.extensions["inktime_database"].session() as connection:
        connection.execute("UPDATE jobs SET analysis_spec_json='{' WHERE id=?", (job_id,))
        job_before = dict(connection.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())
        job_items_before = [
            dict(row) for row in connection.execute("SELECT * FROM job_items WHERE job_id=?", (job_id,))
        ]
    provider_calls = {"build": 0, "retrieve": 0, "enqueue": 0}

    def build_provider(*_args, **_kwargs):
        provider_calls["build"] += 1
        return fake

    fake.retrieve_file = lambda file_id: provider_calls.__setitem__(
        "retrieve", provider_calls["retrieve"] + 1
    ) or {"id": file_id}
    monkeypatch.setattr(service, "_provider", build_provider)
    monkeypatch.setattr(
        service,
        "_enqueue_import",
        lambda *_args, **_kwargs: provider_calls.__setitem__("enqueue", provider_calls["enqueue"] + 1)
        or "unexpected",
    )
    monkeypatch.setattr(
        service,
        "_read_results",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("terminal no-op must not read results")
        ),
    )

    result = service.import_batch(batch_id)

    assert result == {"batch_id": batch_id, "already_imported": True}
    assert dict(repository.get(batch_id)) == batch_before
    assert [dict(item) for item in repository.items(batch_id)] == items_before
    with app.extensions["inktime_database"].session() as connection:
        assert dict(connection.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()) == job_before
        assert [
            dict(row) for row in connection.execute("SELECT * FROM job_items WHERE job_id=?", (job_id,))
        ] == job_items_before
    assert provider_calls == {"build": 0, "retrieve": 0, "enqueue": 0}
    assert fake.downloads == 0


@pytest.mark.parametrize(
    "terminal_status",
    ["completed", "completed_with_errors", "failed", "cancelled", "expired"],
)
@pytest.mark.parametrize("cleanup_status", ["pending", "partial"])
@pytest.mark.parametrize("identity_mode", ["matches", "mismatch"])
def test_terminal_import_pending_cleanup_never_reimports_results(
    app, tmp_path, monkeypatch, terminal_status, cleanup_status, identity_mode
):
    service, fake, repository, batch_id = _prepare_terminal_import_case(
        app, tmp_path, terminal_status, cleanup_status, remote_files=True
    )
    batch_before = dict(repository.get(batch_id))
    items_before = [dict(item) for item in repository.items(batch_id)]
    job_id = str(batch_before["job_id"])
    with app.extensions["inktime_database"].session() as connection:
        job_before = dict(connection.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())
        job_items_before = [
            dict(row) for row in connection.execute("SELECT * FROM job_items WHERE job_id=?", (job_id,))
        ]

    def active_reservations() -> int:
        with app.extensions["inktime_database"].session() as connection:
            return int(
                connection.execute(
                    "SELECT COUNT(*) FROM analysis_batch_items WHERE batch_id=? "
                    "AND status IN ('pending','submitted','upload_unknown','submission_unknown')",
                    (batch_id,),
                ).fetchone()[0]
            )

    provider_calls = {"build": 0, "retrieve": 0, "enqueue": 0}

    def build_provider(*_args, **_kwargs):
        provider_calls["build"] += 1
        return fake

    fake.retrieve_file = lambda file_id: provider_calls.__setitem__(
        "retrieve", provider_calls["retrieve"] + 1
    ) or {"id": file_id}
    monkeypatch.setattr(service, "_provider", build_provider)
    monkeypatch.setattr(
        service,
        "_enqueue_import",
        lambda *_args, **_kwargs: provider_calls.__setitem__("enqueue", provider_calls["enqueue"] + 1)
        or "unexpected",
    )
    monkeypatch.setattr(
        service,
        "_read_results",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("cleanup-only must not read results")),
    )
    if identity_mode == "mismatch":
        original_identity = service.provider_service.identity_snapshot

        def changed_identity(provider_id):
            identity = dict(original_identity(provider_id))
            identity["provider_account_fingerprint"] = "different-provider-context"
            return identity

        monkeypatch.setattr(service.provider_service, "identity_snapshot", changed_identity)

    reservations_before = active_reservations()
    first = service.import_batch(batch_id)
    second = service.import_batch(batch_id)
    final = dict(repository.get(batch_id))

    assert first == {"batch_id": batch_id, "cleanup_only": True}
    assert second in (
        {"batch_id": batch_id, "cleanup_only": True},
        {"batch_id": batch_id, "already_imported": True},
    )
    assert final["status"] == batch_before["status"]
    assert final["remote_status"] == batch_before["remote_status"]
    assert final["completed_at"] == batch_before["completed_at"]
    assert [dict(item) for item in repository.items(batch_id)] == items_before
    assert active_reservations() == reservations_before
    with app.extensions["inktime_database"].session() as connection:
        assert dict(connection.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()) == job_before
        assert [
            dict(row) for row in connection.execute("SELECT * FROM job_items WHERE job_id=?", (job_id,))
        ] == job_items_before
    assert provider_calls["enqueue"] == 0
    assert provider_calls["retrieve"] == 0
    assert fake.downloads == 0
    if identity_mode == "mismatch":
        assert provider_calls["build"] == 0
        assert fake.deleted == []
        assert final["cleanup_status"] == "partial"
        assert final["cleanup_error_code"] == "BATCH-CLEANUP-PROVIDER-MISMATCH"
    else:
        assert provider_calls["build"] == 1
        assert sorted(fake.deleted) == ["file-error", "file-input", "file-output"]
        assert final["cleanup_status"] == "completed"


def _race_terminal_reads(service, batch_id, monkeypatch):
    get = service.batches.get
    barrier = threading.Barrier(2)
    local = threading.local()

    def read(*args, **kwargs):
        row = get(*args, **kwargs)
        if not getattr(local, "read", False):
            local.read = True
            assert row["cleanup_status"] not in {"completed", "not_required"}
            barrier.wait(timeout=5)
        return row

    with monkeypatch.context() as patch:
        patch.setattr(service.batches, "get", read)
        with ThreadPoolExecutor(max_workers=2) as executor:
            return list(executor.map(lambda _: service.import_batch(batch_id), range(2)))


def test_terminal_import_cleanup_claims_are_concurrent_and_idempotent(app, tmp_path, monkeypatch):
    service, fake, repository, batch_id = _prepare_terminal_import_case(
        app, tmp_path, "completed_with_errors", "partial", remote_files=True
    )
    batch_before = dict(repository.get(batch_id))
    items_before = [dict(item) for item in repository.items(batch_id)]
    job_id = str(batch_before["job_id"])
    with app.extensions["inktime_database"].session() as connection:
        job_before = dict(connection.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())
        job_items_before = [
            dict(row) for row in connection.execute("SELECT * FROM job_items WHERE job_id=?", (job_id,))
        ]
    results = _race_terminal_reads(service, batch_id, monkeypatch)

    assert results == [
        {"batch_id": batch_id, "cleanup_only": True},
        {"batch_id": batch_id, "cleanup_only": True},
    ]
    assert service.import_batch(batch_id) == {"batch_id": batch_id, "already_imported": True}
    final = dict(repository.get(batch_id))
    assert final["status"] == batch_before["status"]
    assert final["remote_status"] == batch_before["remote_status"]
    assert final["completed_at"] == batch_before["completed_at"]
    assert final["cleanup_status"] == "completed"
    assert sorted(fake.deleted) == ["file-error", "file-input", "file-output"]
    assert [dict(item) for item in repository.items(batch_id)] == items_before
    with app.extensions["inktime_database"].session() as connection:
        assert dict(connection.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()) == job_before
        assert [
            dict(row) for row in connection.execute("SELECT * FROM job_items WHERE job_id=?", (job_id,))
        ] == job_items_before


@pytest.mark.parametrize("initial_status", ["import_pending", "importing", "finalizing"])
def test_non_terminal_import_states_still_import_results(app, tmp_path, initial_status):
    photo_ids = _prepare_photos(app, tmp_path, count=1)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    batch_id = service.submit(scope="manual_selection", photo_ids=photo_ids, created_by="tester")[
        "batch_ids"
    ][0]
    repository.update_batch(
        batch_id,
        status=initial_status,
        remote_status="completed",
        output_file_id="file-output",
        error_file_id=None,
        input_file_deleted=0,
        output_file_deleted=0,
        cleanup_status="pending",
        cleanup_final_action="complete",
    )

    result = service.import_batch(batch_id)

    assert result == {"batch_id": batch_id, "success": 1, "errors": 0, "missing": 0}
    assert dict(repository.get(batch_id))["status"] == "completed"
    assert fake.downloads == 1
    assert sorted(fake.deleted) == ["file-input", "file-output"]


def test_ambiguous_batch_submission_is_persisted_and_recovery_only_binds_existing_remote(app, tmp_path):
    _prepare_photos(app, tmp_path, count=2)
    fake = AmbiguousFakeBatchProvider()
    service = _wire_fake(app, fake)

    submitted = service.submit(scope="sample", sample_count=100, created_by="tester")
    assert submitted["batch_ids"] == []
    batch_id = submitted["prepared_batch_ids"][0]
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    unknown = dict(repository.get(batch_id))
    assert unknown["status"] == "submission_unknown"
    assert unknown["remote_status"] == "submission_unknown"
    assert unknown["reconciliation_error_code"] == "submission_unknown"
    assert unknown["last_error_code"] is None
    assert unknown["input_file_id"] == "file-input"
    assert all(item["error_code"] == "submission_unknown" for item in repository.items(batch_id))
    assert service.estimate(scope="all_eligible_missing_analysis")["candidate_count"] == 0
    with app.extensions["inktime_database"].session() as connection:
        assert (
            connection.execute(
                "SELECT status,completed_at FROM jobs WHERE id=?", (unknown["job_id"],)
            ).fetchone()["status"]
            == "running"
        )
    with app.extensions["inktime_database"].session() as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM api_usage WHERE batch_id=?", (batch_id,)).fetchone()[0]
            == 0
        )

    recovered = service.recover_submission(batch_id, "batch-existing-123")
    assert recovered == {
        "batch_id": batch_id,
        "remote_batch_id": "batch-existing-123",
        "status": "import_pending",
    }
    assert fake.create_calls == 1
    bound = dict(repository.get(batch_id))
    assert bound["remote_batch_id"] == "batch-existing-123"
    assert bound["status"] == "import_pending"
    assert all(item["status"] == "submitted" for item in repository.items(batch_id))


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("endpoint", "/v1/responses", "BATCH-RECOVERY-OWNERSHIP-002"),
        ("input_file_id", "other-file", "BATCH-RECOVERY-OWNERSHIP-003"),
        (
            "metadata",
            {"inktime_batch_id": "other", "inktime_version": "batch-lifecycle-v1"},
            "BATCH-RECOVERY-OWNERSHIP-005",
        ),
        (
            "metadata",
            {"inktime_batch_id": "__BATCH_ID__", "inktime_version": "old"},
            "BATCH-RECOVERY-OWNERSHIP-006",
        ),
        ("request_counts", {"total": 999}, "BATCH-RECOVERY-OWNERSHIP-008"),
    ],
)
def test_recovery_ownership_mismatch_preserves_local_state_and_does_not_cleanup(
    app, tmp_path, field, value, code
):
    _prepare_photos(app, tmp_path, count=2)
    fake = AmbiguousFakeBatchProvider()
    service = _wire_fake(app, fake)
    submitted = service.submit(scope="sample", sample_count=100, created_by="tester")
    batch_id = submitted["prepared_batch_ids"][0]
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    before = dict(repository.get(batch_id))
    remote_id = "batch-existing-ownership"
    remote = {
        "id": remote_id,
        "endpoint": "/v1/chat/completions",
        "status": "validating",
        "input_file_id": "file-input",
        "metadata": {"inktime_batch_id": batch_id, "inktime_version": "batch-lifecycle-v1"},
        "request_counts": {"total": 2},
    }
    remote[field] = value
    if field == "metadata" and value.get("inktime_batch_id") == "__BATCH_ID__":
        remote[field] = {**value, "inktime_batch_id": batch_id}
    fake.retrieve_batch = lambda _batch_id: remote
    with pytest.raises(BatchLifecycleError) as raised:
        service.recover_submission(batch_id, remote_id)
    assert raised.value.code == code
    assert dict(repository.get(batch_id)) == before
    assert fake.deleted == []


def test_recovery_remote_404_preserves_local_state_and_does_not_cleanup(app, tmp_path):
    _prepare_photos(app, tmp_path, count=1)
    fake = AmbiguousFakeBatchProvider()
    service = _wire_fake(app, fake)
    batch_id = service.submit(scope="sample", sample_count=100, created_by="tester")["prepared_batch_ids"][0]
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    before = dict(repository.get(batch_id))

    def not_found(_batch_id):
        raise ProviderHTTPError("not found", "BATCH-REMOTE-404", http_status=404)

    fake.retrieve_batch = not_found
    with pytest.raises(ProviderHTTPError):
        service.recover_submission(batch_id, "batch-missing")
    assert dict(repository.get(batch_id)) == before
    assert fake.deleted == []


def test_cleanup_retry_only_retries_the_file_that_failed(app, tmp_path):
    _prepare_photos(app, tmp_path, count=2)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    batch_id = service.submit(scope="sample", sample_count=100, created_by="tester")["batch_ids"][0]
    service.poll_due(limit=10)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    repository.update_batch(batch_id, error_file_id="file-error")
    failed_once = {"file-output"}
    original_delete = fake.delete_remote_file

    def delete(file_id):
        if file_id in failed_once:
            failed_once.remove(file_id)
            raise ProviderHTTPError("temporary cleanup failure", "BATCH-CLEANUP-RETRY", http_status=503)
        return original_delete(file_id)

    fake.delete_remote_file = delete
    service.import_batch(batch_id)
    detail = dict(repository.get(batch_id))
    assert detail["cleanup_status"] == "partial"
    assert detail["input_file_deleted"] == 1
    assert detail["output_file_deleted"] == 0
    assert detail["error_file_deleted"] == 1
    service.import_batch(batch_id, cleanup_only=True)
    assert fake.deleted.count("file-input") == 1
    assert fake.deleted.count("file-error") == 1
    assert fake.deleted.count("file-output") == 1
    assert dict(repository.get(batch_id))["cleanup_status"] == "completed"


@pytest.mark.parametrize("damaged", ["{", '{"provider_route": []}'])
def test_poll_plan_parse_failure_preserves_uncertain_remote_work(app, tmp_path, damaged):
    _prepare_photos(app, tmp_path, count=1)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    batch_id = service.submit(scope="sample", sample_count=100, created_by="tester")["batch_ids"][0]
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    batch = dict(repository.get(batch_id))
    original_plan = service.jobs.get(batch["job_id"])["analysis_spec_json"]
    with app.extensions["inktime_database"].session() as connection:
        connection.execute("UPDATE jobs SET analysis_spec_json=? WHERE id=?", (damaged, batch["job_id"]))
    result = service.poll_due(limit=10)
    assert result["enqueued"] == 1
    current = dict(repository.get(batch_id))
    assert current["status"] == "import_pending"
    with pytest.raises(BatchLifecycleError) as deferred:
        service.import_batch(batch_id)
    assert deferred.value.code == "BATCH-IMPORT-DEFERRED"
    assert fake.downloads == 1
    assert dict(repository.get(batch_id))["status"] == "import_pending"
    with app.extensions["inktime_database"].session() as connection:
        assert connection.execute(
            "SELECT line_count FROM batch_result_files WHERE batch_id=? AND source_file='file-output'",
            (batch_id,),
        ).fetchone()[0] == 1
    with pytest.raises(BatchLifecycleError) as caught:
        service.retry_cleanup(batch_id)
    assert caught.value.code == "BATCH-CLEANUP-HELD"
    assert not fake.deleted
    with service.database.transaction() as connection:
        connection.execute("UPDATE jobs SET analysis_spec_json=? WHERE id=?", (original_plan, batch["job_id"]))
    assert service.import_batch(batch_id)["success"] == 1
    service.import_batch(batch_id)
    assert fake.downloads == fake.batch_counter == 1
    with service.database.session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM api_usage").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM photo_analysis").fetchone()[0] == 1


def test_restart_reconciliation_moves_each_external_phase_to_a_safe_exit(app, tmp_path):
    photo_ids = _prepare_photos(app, tmp_path, count=4)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    for index, phase in enumerate(("uploading", "submitting", "validating", "preparing")):
        submitted = service.submit(
            scope="manual_selection", photo_ids=[photo_ids[index]], created_by="tester"
        )
        assert submitted["batch_ids"], (index, phase, submitted)
        batch_id = submitted["batch_ids"][0]
        repository.update_batch(
            batch_id,
            status=phase,
            remote_batch_id=None,
            phase_started_at="2000-01-01T00:00:00+00:00",
        )
        service.poll_due(limit=10)
        current = dict(repository.get(batch_id))
        if phase == "uploading":
            # The input File ID is already durable, so restart recovery can
            # safely continue from uploaded without another POST /files.
            assert current["status"] == "uploaded"
        elif phase in {"submitting", "validating"}:
            assert current["status"] == "submission_unknown"
        else:
            # Stale preparation with a remote side effect is held for
            # reconciliation. Neither release the reservation nor delete.
            assert current["status"] == "preparing"
            assert current["input_file_id"]
            assert current["last_error_code"] == "BATCH-RECOVERY-PREPARING-CLEANUP"
            with pytest.raises(BatchLifecycleError) as held:
                service.retry_cleanup(batch_id)
            assert held.value.code == "BATCH-CLEANUP-HELD"
            assert not fake.deleted


def test_cancel_without_remote_batch_cleans_input_and_abandon_releases_unknown(app, tmp_path):
    photo_ids = _prepare_photos(app, tmp_path, count=2)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    batch_id = service.submit(scope="manual_selection", photo_ids=[photo_ids[0]], created_by="tester")[
        "batch_ids"
    ][0]
    repository.update_batch(batch_id, status="uploaded", remote_batch_id=None)
    cancelled = service.cancel(batch_id)
    assert cancelled["status"] == "cleanup_pending"
    service.import_batch(batch_id, cleanup_only=True)
    assert dict(repository.get(batch_id))["cleanup_status"] == "completed"

    ambiguous = AmbiguousFakeBatchProvider()
    service.provider_service.build_router = lambda *args, **kwargs: ambiguous
    unknown_id = service.submit(scope="manual_selection", photo_ids=[photo_ids[1]], created_by="tester")[
        "prepared_batch_ids"
    ][0]
    repository.update_batch(unknown_id, input_file_id=None, cleanup_status="not_required")
    result = service.abandon(unknown_id, confirmed_no_remote=True)
    assert result["status"] == "failed"


def test_local_cancel_and_abandon_reconcile_parent_job_items(app, tmp_path):
    photo_ids = _prepare_photos(app, tmp_path, count=2)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])

    cancelled_id = service.submit(scope="manual_selection", photo_ids=[photo_ids[0]], created_by="tester")[
        "prepared_batch_ids"
    ][0]
    cancelled = dict(repository.get(cancelled_id))
    repository.update_batch(cancelled_id, status="uploaded", remote_batch_id=None)
    assert service.cancel(cancelled_id)["status"] == "cleanup_pending"
    service.import_batch(cancelled_id, cleanup_only=True)

    abandoned_id = service.submit(scope="manual_selection", photo_ids=[photo_ids[1]], created_by="tester")[
        "prepared_batch_ids"
    ][0]
    abandoned = dict(repository.get(abandoned_id))
    repository.update_batch(
        abandoned_id,
        status="submission_unknown",
        remote_status="submission_unknown",
        input_file_id=None,
        remote_batch_id=None,
        cleanup_status="not_required",
    )
    assert service.abandon(abandoned_id, confirmed_no_remote=True)["status"] == "failed"

    with app.extensions["inktime_database"].session() as connection:
        cancelled_item = connection.execute(
            "SELECT status FROM job_items WHERE job_id=?", (cancelled["job_id"],)
        ).fetchone()
        cancelled_job = connection.execute(
            "SELECT status FROM jobs WHERE id=?", (cancelled["job_id"],)
        ).fetchone()
        abandoned_item = connection.execute(
            "SELECT status FROM job_items WHERE job_id=?", (abandoned["job_id"],)
        ).fetchone()
        abandoned_job = connection.execute(
            "SELECT status FROM jobs WHERE id=?", (abandoned["job_id"],)
        ).fetchone()
    assert cancelled_item["status"] == "cancelled"
    assert cancelled_job["status"] == "cancelled"
    assert abandoned_item["status"] == "failed"
    assert abandoned_job["status"] in {"failed", "completed_with_errors"}


def test_cleanup_not_required_rejects_remote_file_id(app, tmp_path):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    service = _wire_fake(app, FakeBatchProvider())
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    batch_id = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")[
        "prepared_batch_ids"
    ][0]
    with pytest.raises(sqlite3.IntegrityError):
        repository.update_batch(
            batch_id,
            status="failed",
            remote_status="failed",
            cleanup_status="not_required",
        )
    with pytest.raises(BatchLifecycleError) as held:
        service.retry_cleanup(batch_id)
    assert held.value.code == "BATCH-CLEANUP-HELD"
    assert dict(repository.get(batch_id))["status"] == "validating"


def test_control_plane_fake_batch_100_sample_end_to_end(app, tmp_path):
    _prepare_photos(app, tmp_path, count=100)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    submitted = service.submit(scope="sample", sample_count=100, created_by="tester")
    assert submitted["candidate_count"] == 100
    batch_id = submitted["batch_ids"][0]
    service.poll_due(limit=10)
    imported = service.import_batch(batch_id)
    assert imported == {"batch_id": batch_id, "success": 100, "errors": 0, "missing": 0}
    detail = service.get_detail(batch_id)
    assert detail["status"] == "completed"
    assert detail["imported_items"] == 100
    assert detail["schema_success_rate"] == 100.0
    assert detail["actual_jsonl_bytes"] > 0
    assert detail["peak_rss_bytes"] > 0


def test_concurrent_submit_keeps_one_reservation_and_one_remote_batch(app, tmp_path):
    photo_ids = _prepare_photos(app, tmp_path, count=1)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    reservation_barrier = threading.Barrier(2)
    original_create = service.jobs.create

    def synchronized_create(*args, **kwargs):
        reservation_barrier.wait(timeout=10)
        return original_create(*args, **kwargs)

    service.jobs.create = synchronized_create

    def submit_once():
        try:
            return service.submit(scope="manual_selection", photo_ids=photo_ids, created_by="tester")
        except BatchLifecycleError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = [future.result(timeout=30) for future in [executor.submit(submit_once) for _ in range(2)]]

    assert sorted(result if isinstance(result, str) else "success" for result in results) == [
        "BATCH-RESERVATION-CONFLICT",
        "success",
    ]
    with app.extensions["inktime_database"].session() as connection:
        batch_count = int(connection.execute("SELECT COUNT(*) FROM analysis_batches").fetchone()[0])
        item_count = int(connection.execute("SELECT COUNT(*) FROM analysis_batch_items").fetchone()[0])
        valid_job_count = int(
            connection.execute(
                "SELECT COUNT(*) FROM jobs WHERE kind='analysis_batch' AND status NOT IN ('failed','cancelled')"
            ).fetchone()[0]
        )
    assert batch_count == 1
    assert item_count == 1
    assert valid_job_count == 1
    assert fake.custom_ids


def test_upload_and_submission_claims_are_compare_and_swap_single_winner(app):
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    _insert_batch(app, "claim-upload", "preparing")
    barrier = threading.Barrier(2)

    def upload_claim(index: int):
        barrier.wait(timeout=5)
        return repository.claim_upload("claim-upload", f"owner-{index}", f"upload-{index}", _future_lease())

    with ThreadPoolExecutor(max_workers=2) as executor:
        upload_results = list(executor.map(upload_claim, range(2)))
    assert sorted(upload_results) == [False, True]

    upload_owner = next(index for index, result in enumerate(upload_results) if result)
    repository.complete_upload(
        "claim-upload",
        f"upload-{upload_owner}",
        f"owner-{upload_owner}",
        "file-claim",
    )
    barrier = threading.Barrier(2)

    def submission_claim(index: int):
        barrier.wait(timeout=5)
        return repository.claim_submission(
            "claim-upload", f"submit-owner-{index}", f"submit-{index}", _future_lease()
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        submission_results = list(executor.map(submission_claim, range(2)))
    assert sorted(submission_results) == [False, True]


def test_concurrent_submitters_claim_external_upload_and_create_once(app, tmp_path):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = CountingBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    submitted = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")
    batch_id = submitted["batch_ids"][0]
    batch = dict(repository.get(batch_id))
    fake.upload_calls = 0
    fake.create_calls = 0
    repository.update_batch(
        batch_id,
        status="preparing",
        remote_status=None,
        input_file_id=None,
        remote_batch_id=None,
        upload_attempt_id=None,
        submission_attempt_id=None,
        last_error_code=None,
        last_error_message=None,
    )
    for item in repository.items(batch_id):
        repository.update_item(str(item["id"]), status="pending", error_code=None, error_message=None)
    plan = service._plan()[0]
    barrier = threading.Barrier(2)

    def submit_one():
        barrier.wait(timeout=5)
        try:
            service._submit_one(batch_id, plan)
            return "submitted"
        except BatchLifecycleError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(lambda _value: submit_one(), range(2)))
    assert outcomes.count("submitted") == 1
    assert fake.upload_calls == 1
    assert fake.create_calls == 1
    assert dict(repository.get(batch_id))["status"] == "validating"
    assert batch["input_file_id"] == "file-counted"


def test_late_remote_response_cannot_regress_terminal_or_cleanup_state(app):
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    _insert_batch(app, "monotonic", "validating")
    repository.update_batch("monotonic", remote_batch_id="remote-monotonic")
    completed = repository.set_status_from_remote(
        "monotonic",
        {"id": "remote-monotonic", "status": "completed", "output_file_id": "file-out"},
    )
    assert completed == "import_pending"
    after_completed = dict(repository.get("monotonic"))
    assert after_completed["completed_at"] is not None
    assert (
        repository.set_status_from_remote("monotonic", {"id": "remote-monotonic", "status": "in_progress"})
        == "ignored_stale"
    )
    assert dict(repository.get("monotonic"))["completed_at"] == after_completed["completed_at"]

    repository.update_batch("monotonic", status="cleanup_pending", cleanup_status="partial")
    before_cleanup = dict(repository.get("monotonic"))
    assert (
        repository.set_status_from_remote("monotonic", {"id": "remote-monotonic", "status": "completed"})
        == "ignored_stale"
    )
    current = dict(repository.get("monotonic"))
    assert current["status"] == before_cleanup["status"]
    assert current["output_file_id"] == before_cleanup["output_file_id"]


def test_recovery_binding_and_job_reopen_roll_back_as_one_transaction(app, tmp_path, monkeypatch):
    _prepare_photos(app, tmp_path, count=1)
    fake = AmbiguousFakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    batch_id = service.submit(scope="sample", sample_count=100, created_by="tester")["prepared_batch_ids"][0]
    before = dict(repository.get(batch_id))

    reopen = service.jobs.reopen_batch_job

    def fail_reopen(_job_id, *, batch_id, connection=None):
        raise RuntimeError("injected reopen failure")

    monkeypatch.setattr(service.jobs, "reopen_batch_job", fail_reopen)
    with pytest.raises(RuntimeError):
        service.recover_submission(batch_id, "batch-atomic-recovery")
    assert dict(repository.get(batch_id)) == before
    assert all(item["status"] == "submission_unknown" for item in repository.items(batch_id))
    assert fake.deleted == []
    # The standalone path must commit its event before it closes its connection.
    with service.database.transaction() as connection:
        connection.execute("UPDATE jobs SET status='failed' WHERE id=?", (before["job_id"],))
    assert reopen(before["job_id"], batch_id=batch_id)
    with service.database.session() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM job_events WHERE job_id=? AND event='batch_reopened'", (before["job_id"],)
        ).fetchone()[0] == 1



def test_retry_cleanup_completed_is_idempotent_without_enqueue(app, tmp_path, monkeypatch):
    _prepare_photos(app, tmp_path, count=1)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    batch_id = service.submit(scope="sample", sample_count=100, created_by="tester")["batch_ids"][0]
    service.poll_due(limit=20)
    service.import_batch(batch_id)
    calls: list[str] = []
    monkeypatch.setattr(service, "_enqueue_import", lambda *args, **kwargs: calls.append("enqueue"))
    assert service.retry_cleanup(batch_id) == {
        "status": "completed",
        "already_cleaned": True,
        "batch_id": batch_id,
    }
    assert service.retry_cleanup(batch_id)["already_cleaned"] is True
    assert calls == []


def test_cleanup_crash_after_remote_delete_reconciles_without_second_delete(app, tmp_path, monkeypatch):
    _prepare_photos(app, tmp_path, count=1)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    batch_id = service.submit(scope="sample", sample_count=100, created_by="tester")["batch_ids"][0]
    service.poll_due(limit=20)
    repository.update_batch(batch_id, error_file_id="file-error")

    def already_gone(_file_id):
        raise ProviderHTTPError("file is gone", "BATCH-FILE-NOT-FOUND", http_status=404)

    fake.retrieve_file = already_gone
    original_complete = service.batches.complete_cleanup_file
    crashed = {"value": True}

    def crash_after_remote_delete(current_id, file_kind, owner):
        if crashed["value"]:
            crashed["value"] = False
            raise RuntimeError("injected process death after DELETE")
        return original_complete(current_id, file_kind, owner)

    monkeypatch.setattr(service.batches, "complete_cleanup_file", crash_after_remote_delete)
    with pytest.raises(RuntimeError):
        service.import_batch(batch_id)
    assert fake.deleted.count("file-input") == 1
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            "UPDATE analysis_batches SET side_effect_lease_until=? WHERE id=?",
            ("2000-01-01T00:00:00+00:00", batch_id),
        )
    monkeypatch.setattr(service.batches, "complete_cleanup_file", original_complete)
    service.import_batch(batch_id, cleanup_only=True)
    assert fake.deleted.count("file-input") == 1
    assert fake.deleted.count("file-output") == 1
    assert fake.deleted.count("file-error") == 1
    assert dict(repository.get(batch_id))["cleanup_status"] == "completed"


def test_concurrent_cleanup_workers_do_not_duplicate_delete_or_regress_success(app, tmp_path):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    batch_id = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")[
        "batch_ids"
    ][0]
    item_id = str(repository.items(batch_id)[0]["id"])
    repository.update_item(item_id, status="failed")
    _archive_cleanup_results(app, batch_id)
    repository.update_batch(
        batch_id,
        status="cleanup_pending",
        remote_status="failed",
        cleanup_final_action="complete",
        cleanup_status="partial",
        input_file_id="file-input",
        output_file_id="file-output",
        error_file_id="file-error",
        input_file_deleted=0,
        output_file_deleted=0,
        error_file_deleted=0,
    )
    original_delete = fake.delete_remote_file
    delete_lock = threading.Lock()

    def slow_delete(file_id: str):
        with delete_lock:
            result = original_delete(file_id)
            time.sleep(0.05)
            return result

    fake.delete_remote_file = slow_delete
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(lambda _value: service.import_batch(batch_id, cleanup_only=True), range(2))
        )

    assert all(result["cleanup_only"] is True for result in results)
    assert sorted(fake.deleted) == ["file-error", "file-input", "file-output"]
    final = dict(repository.get(batch_id))
    assert final["cleanup_status"] == "completed"
    assert final["status"] == "failed"


def _assert_terminal_batch_invariants(app, batch_id: str):
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    batch = dict(repository.get(batch_id))
    assert batch["status"] in {"completed", "completed_with_errors", "failed", "expired", "cancelled"}
    assert not {
        item["status"]
        for item in repository.items(batch_id)
        if item["status"] in {"pending", "submitted", "upload_unknown", "submission_unknown"}
    }
    assert batch["cleanup_status"] in {"completed", "not_required"}
    assert batch["cleanup_completed_at"] is not None
    if batch["input_file_id"]:
        assert batch["input_file_deleted"] == 1
    if batch["output_file_id"]:
        assert batch["output_file_deleted"] == 1
    if batch["error_file_id"]:
        assert batch["error_file_deleted"] == 1
    if batch["job_id"]:
        with app.extensions["inktime_database"].session() as connection:
            active_job_items = int(
                connection.execute(
                    "SELECT COUNT(*) FROM job_items WHERE job_id=? AND status IN ('pending','running','retrying')",
                    (batch["job_id"],),
                ).fetchone()[0]
            )
        assert active_job_items == 0


@pytest.mark.parametrize(
    ("initial_status", "remote_status", "item_status"),
    [
        ("completed", None, "imported"),
        ("completed_with_errors", None, "failed"),
        ("failed", None, "failed"),
        ("cancelled", None, "cancelled"),
        ("expired", None, "expired"),
    ],
)
def test_cleanup_retry_preserves_existing_terminal_semantic(
    app, tmp_path, initial_status, remote_status, item_status
):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    batch_id = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")[
        "batch_ids"
    ][0]
    item_id = str(repository.items(batch_id)[0]["id"])
    repository.update_item(item_id, status=item_status)
    _archive_cleanup_results(app, batch_id)
    repository.update_batch(
        batch_id,
        status=initial_status,
        remote_status=remote_status,
        completed_at="2026-08-01T00:00:00+00:00",
        input_file_id="file-input",
        output_file_id="file-output",
        error_file_id="file-error",
        cleanup_status="partial",
        cleanup_final_action="none",
        input_file_deleted=0,
        output_file_deleted=0,
        error_file_deleted=0,
    )

    cancelled = service.cancel(batch_id)
    assert cancelled["status"] == initial_status
    assert cancelled["cleanup_pending"] is True
    retried = service.retry_cleanup(batch_id)
    assert retried["status"] == initial_status
    assert retried["cleanup_pending"] is True
    service.import_batch(batch_id, cleanup_only=True)
    service.retry_cleanup(batch_id)
    service.import_batch(batch_id, cleanup_only=True)

    final = dict(repository.get(batch_id))
    assert final["status"] == initial_status
    assert final["cleanup_status"] == "completed"
    assert final["cleanup_final_action"] == ("cancel" if initial_status == "cancelled" else "complete")
    assert fake.deleted.count("file-input") == 1
    assert fake.deleted.count("file-output") == 1
    assert fake.deleted.count("file-error") == 1


@pytest.mark.parametrize(("intent", "terminal"), [("cancel", "cancelled"), ("abandon", "failed")])
def test_cleanup_final_action_survives_partial_delete_retry_and_atomically_finalizes(
    app, tmp_path, intent, terminal
):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    batch_id = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")[
        "batch_ids"
    ][0]
    _archive_cleanup_results(app, batch_id)
    if intent == "cancel":
        repository.update_batch(batch_id, status="uploaded", remote_batch_id=None)
    else:
        repository.update_batch(
            batch_id,
            status="submission_unknown",
            remote_status="submission_unknown",
            remote_batch_id=None,
        )
    repository.update_batch(batch_id, output_file_id="file-output", error_file_id="file-error")
    calls: dict[str, int] = {"file-input": 0, "file-output": 0, "file-error": 0}

    def delete_once_fails(file_id: str):
        calls[file_id] += 1
        if file_id == "file-output" and calls[file_id] == 1:
            raise ProviderHTTPError("transient cleanup failure", "BATCH-CLEANUP-500", http_status=500)
        fake.deleted.append(file_id)
        return {"id": file_id, "deleted": True}

    fake.delete_remote_file = delete_once_fails
    if intent == "cancel":
        assert service.cancel(batch_id)["status"] == "cleanup_pending"
    else:
        assert service.abandon(batch_id, confirmed_no_remote=True)["status"] == "cleanup_pending"
    service.import_batch(batch_id, cleanup_only=True)
    partial = dict(repository.get(batch_id))
    assert partial["cleanup_status"] == "partial"
    assert partial["cleanup_final_action"] == intent
    assert partial["cleanup_error_code"] == "BATCH-CLEANUP-500"
    service.retry_cleanup(batch_id)
    service.import_batch(batch_id, cleanup_only=True)
    final = dict(repository.get(batch_id))
    assert final["status"] == terminal
    assert final["cleanup_final_action"] == intent
    assert final["cleanup_status"] == "completed"
    assert calls == {"file-input": 1, "file-output": 2, "file-error": 1}
    _assert_terminal_batch_invariants(app, batch_id)


def test_upload_unknown_retry_cleanup_requires_operator_and_keeps_reservation(app, tmp_path):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = UploadUnknownFakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    batch_id = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")[
        "prepared_batch_ids"
    ][0]
    before = dict(repository.get(batch_id))
    assert service.retry_cleanup(batch_id) == {"status": "operator_action_required", "batch_id": batch_id}
    assert service.retry_cleanup(batch_id) == {"status": "operator_action_required", "batch_id": batch_id}
    held = dict(repository.get(batch_id))
    assert held["status"] == "upload_unknown"
    assert held["cleanup_status"] == "pending"
    assert held["cleanup_completed_at"] is None
    assert held == before
    assert fake.upload_calls == 1
    assert fake.deleted == []
    assert all(item["status"] == "upload_unknown" for item in repository.items(batch_id))


def test_local_cancel_finalization_rolls_back_batch_items_and_parent_job_together(app, tmp_path, monkeypatch):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = service.batches
    batch_id = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")[
        "batch_ids"
    ][0]
    repository.update_batch(
        batch_id,
        status="uploaded",
        remote_status="uploaded",
        remote_batch_id=None,
        input_file_id=None,
    )
    before_batch = dict(repository.get(batch_id))
    before_items = [dict(item) for item in repository.items(batch_id)]
    original_totals = repository._item_totals_locked

    def fail_after_item_updates(*_args, **_kwargs):
        raise RuntimeError("injected finalization transaction failure")

    monkeypatch.setattr(repository, "_item_totals_locked", fail_after_item_updates)
    with pytest.raises(RuntimeError, match="injected finalization"):
        service.cancel(batch_id)
    monkeypatch.setattr(repository, "_item_totals_locked", original_totals)
    assert dict(repository.get(batch_id))["status"] == before_batch["status"]
    assert [dict(item)["status"] for item in repository.items(batch_id)] == [
        item["status"] for item in before_items
    ]
    with app.extensions["inktime_database"].session() as connection:
        job_status = connection.execute(
            "SELECT status FROM jobs WHERE id=?", (before_batch["job_id"],)
        ).fetchone()[0]
    assert job_status in {"running", "pending", "retrying"}


@pytest.mark.parametrize("kind", ["invalid_jsonl", "unexpected_custom_id"])
def test_reconciliation_error_survives_cleanup_and_finishes_with_errors(app, tmp_path, kind):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    batch_id = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")[
        "batch_ids"
    ][0]
    service.poll_due(limit=20)
    original_download = fake.download_file_content

    def download_with_reconciliation_error(file_id, destination):
        path = original_download(file_id, destination)
        if kind == "invalid_jsonl":
            path.open("a", encoding="utf-8").write("not-json\n")
        else:
            path.open("a", encoding="utf-8").write(
                json.dumps(
                    {
                        "custom_id": "ibt:ffffffff-ffff-ffff-ffff-ffffffffffff",
                        "response": {"status_code": 400, "body": {}},
                    }
                )
                + "\n"
            )
        return path

    fake.download_file_content = download_with_reconciliation_error
    result = service.import_batch(batch_id)
    assert result["success"] == 1
    final = dict(repository.get(batch_id))
    assert final["status"] == "completed_with_errors"
    assert final["reconciliation_error_code"] == kind
    assert final["cleanup_final_action"] == "complete"
    _assert_terminal_batch_invariants(app, batch_id)


@pytest.mark.parametrize(
    "identity_field",
    [
        "provider_base_url_fingerprint",
        "provider_project_id",
        "provider_account_fingerprint",
    ],
)
def test_malformed_frozen_plan_refuses_cleanup_when_provider_identity_changes(
    app, tmp_path, monkeypatch, identity_field
):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    batch_id = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")[
        "batch_ids"
    ][0]
    batch = dict(repository.get(batch_id))
    with app.extensions["inktime_database"].session() as connection:
        connection.execute("UPDATE jobs SET analysis_spec_json='{' WHERE id=?", (batch["job_id"],))
    original_identity = service.provider_service.identity_snapshot

    def changed_identity(provider_id):
        identity = dict(original_identity(provider_id))
        identity[identity_field] = "different-provider-context"
        return identity

    monkeypatch.setattr(service.provider_service, "identity_snapshot", changed_identity)
    with pytest.raises(BatchLifecycleError) as caught:
        service.import_batch(batch_id)
    assert caught.value.code == "BATCH-IMPORT-DEFERRED"
    held = dict(repository.get(batch_id))
    assert held["status"] == batch["status"]
    assert held["last_error_code"] == "BATCH-IMPORT-PLAN-001"
    assert held["input_file_deleted"] == 0
    assert fake.deleted == []


@pytest.mark.parametrize(
    ("initial_status", "remote_status", "item_status"),
    [
        ("completed", "completed", "imported"),
        ("completed_with_errors", "completed", "failed"),
        ("failed", "failed", "failed"),
        ("cancelled", "cancelled", "cancelled"),
        ("expired", "expired", "expired"),
    ],
)
@pytest.mark.parametrize(
    ("plan_value", "identity_mode"),
    [
        ("{", "matches"),
        ("{", "mismatch"),
        (None, "matches"),
        (None, "mismatch"),
    ],
)
def test_frozen_plan_failure_preserves_every_terminal_semantic(
    app,
    tmp_path,
    monkeypatch,
    initial_status,
    remote_status,
    item_status,
    plan_value,
    identity_mode,
):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    batch_id = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")[
        "batch_ids"
    ][0]
    item = dict(repository.items(batch_id)[0])
    repository.update_item(str(item["id"]), status=item_status)
    completed_at = "2026-08-01T00:00:00+00:00"
    _archive_cleanup_results(app, batch_id)
    repository.update_batch(
        batch_id,
        status=initial_status,
        remote_status=remote_status,
        completed_at=completed_at,
        input_file_id="file-input",
        output_file_id="file-output",
        error_file_id="file-error",
        cleanup_status="partial",
        cleanup_final_action="none",
        input_file_deleted=0,
        output_file_deleted=0,
        error_file_deleted=0,
    )
    batch = dict(repository.get(batch_id))
    job_id = str(batch["job_id"])
    with app.extensions["inktime_database"].transaction() as connection:
        connection.execute("UPDATE jobs SET status='running',completed_at=NULL WHERE id=?", (job_id,))
        connection.execute(
            "UPDATE job_items SET status='running',completed_at=NULL,error_code=NULL WHERE id=?",
            (item["job_item_id"],),
        )
        job_item_before = dict(
            connection.execute("SELECT * FROM job_items WHERE id=?", (item["job_item_id"],)).fetchone()
        )
    item_before = dict(repository.items(batch_id)[0])

    def active_reservations() -> int:
        with app.extensions["inktime_database"].session() as connection:
            return int(
                connection.execute(
                    "SELECT COUNT(*) FROM analysis_batch_items WHERE batch_id=? "
                    "AND status IN ('pending','submitted','upload_unknown','submission_unknown')",
                    (batch_id,),
                ).fetchone()[0]
            )

    active_reservations_before = active_reservations()

    if identity_mode == "mismatch":
        original_identity = service.provider_service.identity_snapshot

        def changed_identity(provider_id):
            identity = dict(original_identity(provider_id))
            identity["provider_account_fingerprint"] = "different-provider-context"
            return identity

        monkeypatch.setattr(service.provider_service, "identity_snapshot", changed_identity)

    with app.extensions["inktime_database"].session() as connection:
        connection.execute("UPDATE jobs SET analysis_spec_json=? WHERE id=?", (plan_value, job_id))
        job_before = dict(connection.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())

    first_retry = service.retry_cleanup(batch_id)
    second_retry = service.retry_cleanup(batch_id)
    assert first_retry["status"] == initial_status
    assert second_retry["status"] == initial_status
    result = service.import_batch(batch_id)
    assert result == {"batch_id": batch_id, "cleanup_only": True}

    final = dict(repository.get(batch_id))
    assert final["status"] == initial_status
    assert final["remote_status"] == remote_status
    assert final["completed_at"] == completed_at
    assert final["input_file_deleted"] == (0 if identity_mode == "mismatch" else 1)
    assert final["output_file_deleted"] == (0 if identity_mode == "mismatch" else 1)
    assert final["error_file_deleted"] == (0 if identity_mode == "mismatch" else 1)
    if identity_mode == "mismatch":
        assert final["cleanup_status"] == "partial"
        assert final["cleanup_error_code"] == "BATCH-CLEANUP-PROVIDER-MISMATCH"
        assert fake.deleted == []
    else:
        assert final["cleanup_status"] == "completed"
        assert final["cleanup_final_action"] == ("cancel" if initial_status == "cancelled" else "complete")
        assert sorted(fake.deleted) == ["file-error", "file-input", "file-output"]

    assert dict(repository.items(batch_id)[0]) == item_before
    assert active_reservations() == active_reservations_before
    with app.extensions["inktime_database"].session() as connection:
        assert dict(connection.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()) == job_before
        assert (
            dict(connection.execute("SELECT * FROM job_items WHERE id=?", (item["job_item_id"],)).fetchone())
            == job_item_before
        )


@pytest.mark.parametrize(
    ("error_status", "error_code"),
    [
        (404, "BATCH-FILE-NOT-FOUND"),
        (410, "BATCH-FILE-GONE"),
        (None, "BATCH-FILE-EXPIRED"),
    ],
)
def test_terminal_frozen_plan_cleanup_converges_missing_or_expired_files(
    app, tmp_path, error_status, error_code
):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    batch_id = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")[
        "batch_ids"
    ][0]
    item_id = str(repository.items(batch_id)[0]["id"])
    repository.update_item(item_id, status="failed")
    _archive_cleanup_results(app, batch_id)
    repository.update_batch(
        batch_id,
        status="completed_with_errors",
        remote_status="completed",
        completed_at="2026-08-01T00:00:00+00:00",
        input_file_id="file-input",
        output_file_id="file-output",
        error_file_id="file-error",
        cleanup_status="partial",
        cleanup_final_action="none",
        input_file_deleted=0,
        output_file_deleted=0,
        error_file_deleted=0,
    )

    def already_gone(_file_id):
        raise ProviderHTTPError("remote file is gone", error_code, http_status=error_status)

    fake.delete_remote_file = already_gone
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            "UPDATE jobs SET analysis_spec_json='{' WHERE id=?",
            (dict(repository.get(batch_id))["job_id"],),
        )

    service.import_batch(batch_id)
    final = dict(repository.get(batch_id))
    assert final["status"] == "completed_with_errors"
    assert final["completed_at"] == "2026-08-01T00:00:00+00:00"
    assert final["cleanup_status"] == "completed"
    assert [final[key] for key in ("input_file_deleted", "output_file_deleted", "error_file_deleted")] == [
        1,
        1,
        1,
    ]


def test_terminal_frozen_plan_cleanup_is_safe_for_two_schedulers_and_retry_replay(app, tmp_path, monkeypatch):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    batch_id = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")[
        "batch_ids"
    ][0]
    item = dict(repository.items(batch_id)[0])
    repository.update_item(str(item["id"]), status="failed")
    _archive_cleanup_results(app, batch_id)
    repository.update_batch(
        batch_id,
        status="failed",
        remote_status="failed",
        completed_at="2026-08-01T00:00:00+00:00",
        input_file_id="file-input",
        output_file_id="file-output",
        error_file_id="file-error",
        cleanup_status="partial",
        cleanup_final_action="none",
        input_file_deleted=0,
        output_file_deleted=0,
        error_file_deleted=0,
    )
    batch = dict(repository.get(batch_id))
    with app.extensions["inktime_database"].session() as connection:
        connection.execute("UPDATE jobs SET analysis_spec_json='{' WHERE id=?", (batch["job_id"],))
        job_before = dict(connection.execute("SELECT * FROM jobs WHERE id=?", (batch["job_id"],)).fetchone())
    item_before = dict(repository.items(batch_id)[0])
    monkeypatch.setattr(service, "_enqueue_import", lambda *_args, **_kwargs: "held")

    results = _race_terminal_reads(service, batch_id, monkeypatch)

    assert results == [
        {"batch_id": batch_id, "cleanup_only": True},
        {"batch_id": batch_id, "cleanup_only": True},
    ]
    assert service.import_batch(batch_id) == {"batch_id": batch_id, "already_imported": True}
    service.retry_cleanup(batch_id)
    service.import_batch(batch_id)
    final = dict(repository.get(batch_id))
    assert final["status"] == "failed"
    assert final["completed_at"] == "2026-08-01T00:00:00+00:00"
    assert final["cleanup_status"] == "completed"
    assert fake.deleted.count("file-input") == 1
    assert fake.deleted.count("file-output") == 1
    assert fake.deleted.count("file-error") == 1
    assert dict(repository.items(batch_id)[0]) == item_before
    with app.extensions["inktime_database"].session() as connection:
        assert (
            dict(connection.execute("SELECT * FROM jobs WHERE id=?", (batch["job_id"],)).fetchone())
            == job_before
        )


def test_non_terminal_malformed_frozen_plan_retains_fail_closed_behavior(app, tmp_path):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    batch_id = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")[
        "batch_ids"
    ][0]
    batch = dict(repository.get(batch_id))
    repository.update_batch(
        batch_id,
        status="uploaded",
        remote_status="uploaded",
        remote_batch_id=None,
        input_file_id=None,
        output_file_id="file-output",
        cleanup_status="pending",
        cleanup_final_action="none",
        input_file_deleted=0,
        output_file_deleted=0,
    )
    with app.extensions["inktime_database"].session() as connection:
        connection.execute("UPDATE jobs SET analysis_spec_json='{' WHERE id=?", (batch["job_id"],))

    with pytest.raises(BatchLifecycleError) as caught:
        service.import_batch(batch_id)
    assert caught.value.code == "BATCH-IMPORT-DEFERRED"
    held = dict(repository.get(batch_id))
    assert held["status"] == "uploaded"
    assert held["output_file_deleted"] == 0
    assert not fake.deleted


def test_terminal_restart_reconciliation_only_records_cleanup_hold(app, tmp_path, monkeypatch):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    service = _wire_fake(app, FakeBatchProvider())
    repository = AnalysisBatchRepository(app.extensions["inktime_database"])
    batch_id = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")[
        "batch_ids"
    ][0]
    item_id = str(repository.items(batch_id)[0]["id"])
    repository.update_item(item_id, status="failed")
    item = dict(repository.items(batch_id)[0])
    repository.update_batch(
        batch_id,
        status="expired",
        remote_status="expired",
        completed_at="2026-08-01T00:00:00+00:00",
        input_file_id="file-input",
        cleanup_status="partial",
        cleanup_final_action="none",
        input_file_deleted=0,
    )
    batch = dict(repository.get(batch_id))
    monkeypatch.setattr(service, "_enqueue_import", lambda *_args, **_kwargs: "held")
    with app.extensions["inktime_database"].session() as connection:
        job_before = dict(connection.execute("SELECT * FROM jobs WHERE id=?", (batch["job_id"],)).fetchone())
        job_item_before = dict(
            connection.execute("SELECT * FROM job_items WHERE id=?", (item["job_item_id"],)).fetchone()
        )

    assert service._handle_frozen_plan_failure(batch_id, "BATCH-RESTART-PLAN-001", "restart hold") is True
    held = dict(repository.get(batch_id))
    assert held["status"] == "expired"
    assert held["remote_status"] == "expired"
    assert held["completed_at"] == "2026-08-01T00:00:00+00:00"
    assert held["cleanup_status"] == "pending"
    assert held["cleanup_error_code"] == "BATCH-RESTART-PLAN-001"
    service._mark_unknown_after_restart(held, upload=True)
    after_restart_guard = dict(repository.get(batch_id))
    assert after_restart_guard["status"] == "expired"
    assert after_restart_guard["remote_status"] == "expired"
    assert after_restart_guard["completed_at"] == "2026-08-01T00:00:00+00:00"
    assert dict(repository.items(batch_id)[0]) == item
    with app.extensions["inktime_database"].session() as connection:
        assert (
            dict(connection.execute("SELECT * FROM jobs WHERE id=?", (batch["job_id"],)).fetchone())
            == job_before
        )
        assert (
            dict(connection.execute("SELECT * FROM job_items WHERE id=?", (item["job_item_id"],)).fetchone())
            == job_item_before
        )


def test_upload_and_submission_claims_receive_fresh_leases(app, tmp_path, monkeypatch):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = CountingBatchProvider()
    service = _wire_fake(app, fake)
    repository = service.batches
    leases = iter(["2099-01-01T00:00:00+00:00", "2099-01-02T00:00:00+00:00"])
    claimed: list[tuple[str, str]] = []
    original_upload = repository.claim_upload
    original_submission = repository.claim_submission
    monkeypatch.setattr(service, "_side_effect_lease_until", lambda _provider_id: next(leases))

    def claim_upload(*args):
        claimed.append(("upload", args[-1]))
        return original_upload(*args)

    def claim_submission(*args):
        claimed.append(("submission", args[-1]))
        return original_submission(*args)

    monkeypatch.setattr(repository, "claim_upload", claim_upload)
    monkeypatch.setattr(repository, "claim_submission", claim_submission)
    service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")
    assert claimed == [
        ("upload", "2099-01-01T00:00:00+00:00"),
        ("submission", "2099-01-02T00:00:00+00:00"),
    ]
    assert fake.upload_calls >= 1
    assert fake.create_calls >= 1


@pytest.mark.parametrize("defect", ["incomplete", "severe_blur"])
def test_batch_waits_for_local_checks_and_rechecks_quality(app, tmp_path, defect):
    photo_ids = _prepare_photos(app, tmp_path, count=2)
    with app.extensions["inktime_database"].session() as connection:
        if defect == "incomplete":
            connection.execute("UPDATE photos SET local_features_status='pending' WHERE id=?", (photo_ids[0],))
        else:
            connection.execute("UPDATE photos SET blur_score=10,contrast=5 WHERE id=?", (photo_ids[0],))
    service = _wire_fake(app, FakeBatchProvider())
    estimate = service.estimate(scope="all_eligible_missing_analysis")
    assert estimate["candidate_count"] == 1


def test_batch_candidates_exclude_realtime_owner_before_remote_upload(app, tmp_path):
    photo_ids = _prepare_photos(app, tmp_path, count=1)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    service.jobs.create(
        name="realtime", strategy="single", settings={}, created_by=None,
        photo_ids=photo_ids, analysis_fingerprint="different-realtime-plan",
    )
    with pytest.raises(BatchLifecycleError) as caught:
        service.submit(scope="manual_selection", photo_ids=photo_ids)
    assert caught.value.code == "BATCH-CANDIDATE-001"
    assert fake.custom_ids == [] and fake.batch_counter == 0


def test_inherited_full_analysis_is_not_submitted_to_batch_again(app, tmp_path):
    source_id, target_id = _prepare_photos(app, tmp_path, count=2)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    plan, analysis_fp, model = service._plan()
    source = service.photos.get_with_path(source_id)
    target = service.photos.get_with_path(target_id)
    # Make the second fixture an actual byte-identical photo before inheriting.
    (Path(target["root_path"]) / target["relative_path"]).write_bytes(
        (Path(source["root_path"]) / source["relative_path"]).read_bytes()
    )
    with service.database.session() as connection:
        connection.execute("UPDATE photos SET sha256=? WHERE id=?", (source["sha256"], target_id))
    result = valid_result()
    service.photos.save_analysis(
        source_id, None, "single", "fake-batch", model, result, json.dumps(result),
        schema_kind="full", score_kind="semantic", analysis_fingerprint=analysis_fp,
        analysis_spec_json=json.dumps(plan),
    )
    assert service.photos.inherit_existing_analysis(
        target_id, None, analysis_context={"analysis_fingerprint": analysis_fp},
    ) is not None
    assert service.estimate(scope="all_eligible_missing_analysis")["candidate_count"] == 0
    assert fake.custom_ids == [] and fake.batch_counter == 0


@pytest.mark.parametrize("status", ["upload_unknown", "submission_unknown", "cancelling", "import_pending"])
def test_remote_batch_keeps_reservation_after_parent_job_cancel(app, tmp_path, status):
    from inktime.app.repositories.analysis_reservations import AnalysisReservationConflict

    photo_ids = _prepare_photos(app, tmp_path, count=1)
    service = _wire_fake(app, FakeBatchProvider())
    submitted = service.submit(scope="manual_selection", photo_ids=photo_ids)
    batch_id = submitted["batch_ids"][0]
    batch = service.batches.get(batch_id)
    service.jobs.cancel(str(batch["job_id"]))
    service.batches.update_batch(batch_id, status=status)
    assert list(service.jobs.iter_pending_photo_ids(analysis_fingerprint="changed", selection_mode="force_all")) == []
    with pytest.raises(AnalysisReservationConflict):
        service.jobs.create(
            name="realtime", strategy="single", settings={}, created_by=None,
            photo_ids=photo_ids, force_recompute=True,
        )


def test_poll_enqueue_is_database_only_deduplicated_and_restartable(app, monkeypatch):
    from inktime.app.workers.runner import WorkerRunner

    service = app.extensions["inktime_batch_analysis_service"]
    monkeypatch.setattr(service.batches, "list_pollable_due", lambda **kwargs: [{"id": "due"}])
    calls = []
    monkeypatch.setattr(service, "poll_due", lambda **kwargs: calls.append(kwargs) or {"polled": 1})
    first = service.enqueue_poll()
    assert first is not None and calls == []
    assert service.enqueue_poll() == first and calls == []
    # Simulate restart between durable creation and start.
    with service.database.session() as connection:
        connection.execute("UPDATE jobs SET status='pending' WHERE id=?", (first,))
    assert service.enqueue_poll() == first
    assert service.jobs.get(first)["status"] == "running"
    WorkerRunner(app).run_once()
    assert calls == [{"limit": 2}]
    assert service.jobs.get(first)["status"] == "completed"
    assert service.enqueue_poll() != first


def test_sample_bounds_candidate_file_io_before_materialization(app, tmp_path, monkeypatch):
    import inktime.app.services.batch_analysis as module

    _prepare_photos(app, tmp_path, count=8)
    service = _wire_fake(app, FakeBatchProvider())
    original = module.safe_join
    visited = []

    def observed(root, relative, **kwargs):
        visited.append(relative)
        return original(root, relative, **kwargs)

    monkeypatch.setattr(module, "safe_join", observed)
    service.estimate(scope="sample", sample_count=2)
    assert len(visited) <= 2


def test_result_parser_rejects_oversized_line_before_unbounded_read(app, tmp_path):
    service = app.extensions["inktime_batch_analysis_service"]
    output = tmp_path / "oversized.jsonl"
    with output.open("wb") as stream:
        stream.write(b"x" * (4 * 1024 * 1024 + 1))
    with pytest.raises(BatchLifecycleError, match="單行"):
        service._read_results(output, {"id": "unused"}, is_error=False, records={})


def test_result_staging_is_durable_and_raw_receipts_survive_close(app, tmp_path):
    from inktime.app.repositories.batch_result_staging import BatchResultStore

    _prepare_photos(app, tmp_path, count=1)
    service = _wire_fake(app, FakeBatchProvider())
    batch_id = service.submit(scope="sample", sample_count=1, created_by="tester")["batch_ids"][0]
    database = app.extensions["inktime_database"]
    store = BatchResultStore(database, batch_id)
    store["item"] = ("success", {"custom_id": "item"}, {"id": "response"})
    store.save_raw(b'{"custom_id":"item"}\n')
    store.save_raw(b'{"custom_id":"item"}\n')
    reopened = BatchResultStore(database, batch_id)
    reopened.run_id = store.run_id
    assert reopened["item"][2]["id"] == "response"
    assert list(reopened) == ["item"]
    reopened.close()
    assert len(store) == 0
    with database.session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM batch_result_raw WHERE batch_id=?", (batch_id,)).fetchone()[0] == 1


@pytest.mark.parametrize("state", ["started", "response", "completed"])
def test_batch_does_not_resend_a_single_paid_operation_with_any_plan(app, tmp_path, state):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    photo = service.photos.get_with_path(photo_id)
    operations = BillableOperationRepository(service.database)
    operation, _ = operations.begin(str(photo["sha256"]), "another-provider-and-plan")
    if state != "started":
        operations.save_response(operation, ProviderResponse(json.dumps(valid_result()), Usage(100, 20)))
    if state == "completed":
        operations.finish(operation)

    estimate = service.estimate(scope="manual_selection", photo_ids=[photo_id])
    assert estimate["candidate_count"] == 0
    assert estimate["paid_operation_held"] == 1
    assert "即時分析續行" in estimate["paid_operation_hold_message"]
    with pytest.raises(BatchLifecycleError) as error:
        service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")
    assert error.value.code == "BATCH-PAID-OPERATION-HOLD"
    assert fake.batch_counter == 0 and fake.custom_ids == []


@pytest.mark.parametrize("resolution", ["not_sent", "approved"])
def test_definitely_not_sent_and_operator_approved_single_calls_do_not_lock_batch(app, tmp_path, resolution):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    operations = BillableOperationRepository(service.database)
    photo = service.photos.get_with_path(photo_id)
    operation, _ = operations.begin(str(photo["sha256"]), "safe-to-retry")
    if resolution == "not_sent":
        operations.finish(operation, not_sent=True)
    else:
        operations.approve_resend(operation, reason="Administrator reconciled and accepted another request")
    result = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")
    assert len(result["batch_ids"]) == 1
    assert result["paid_operation_held"] == 0
    assert fake.batch_counter == 1


def test_last_batch_submission_guard_catches_single_started_after_preview(app, tmp_path, monkeypatch):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    operations = BillableOperationRepository(service.database)
    photo = service.photos.get_with_path(photo_id)
    create_job = service.jobs.create

    def single_wins_before_batch_job(*args, **kwargs):
        operations.begin(str(photo["sha256"]), "single-started-after-preview")
        return create_job(*args, **kwargs)

    monkeypatch.setattr(service.jobs, "create", single_wins_before_batch_job)
    result = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")
    assert result["batch_ids"] == []
    assert fake.batch_counter == 0 and fake.custom_ids == []
    batch = service.batches.get(result["prepared_batch_ids"][0])
    assert batch["status"] == "failed"
    assert batch["last_error_code"] == "BATCH-PAID-OPERATION-HOLD"


def test_active_batch_blocks_single_for_identical_bytes_and_duplicate_photo_ids(app, tmp_path):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    service = _wire_fake(app, FakeBatchProvider())
    service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")
    photo = service.photos.get_with_path(photo_id)
    alias = "identical-content-different-photo"
    with service.database.transaction() as connection:
        connection.execute(
            "INSERT INTO photos(id,library_id,relative_path,sha256,status,created_at,updated_at) "
            "SELECT ?,library_id,'another-name.jpg',sha256,status,created_at,updated_at FROM photos WHERE id=?",
            (alias, photo_id),
        )
    operations = BillableOperationRepository(service.database)
    with pytest.raises(AnalysisReservationConflict):
        operations.begin(str(photo["sha256"]), "different-provider-plan", context={"photo_id": alias})
    with pytest.raises(AnalysisReservationConflict):
        operations.check_retry(str(photo["sha256"]), "different-provider-plan")
    with pytest.raises(AnalysisReservationConflict):
        service.jobs.create(name="single duplicate", strategy="single", settings={},
                            created_by=None, photo_ids=[alias], force_recompute=True)
    with service.database.session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM billable_operations").fetchone()[0] == 0


def test_queued_batch_owns_bytes_before_preparation_and_cancel_releases_them(app, tmp_path):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    service = _wire_fake(app, FakeBatchProvider())
    photo = service.photos.get_with_path(photo_id)
    job_id = service.jobs.create(kind="analysis_batch", name="not prepared", strategy="single",
                                 settings={}, created_by=None, photo_ids=[photo_id])
    operations = BillableOperationRepository(service.database)
    with pytest.raises(AnalysisReservationConflict):
        operations.begin(str(photo["sha256"]), "single-plan")
    service.jobs.cancel(job_id)
    operation, checkpoint = operations.begin(str(photo["sha256"]), "single-plan")
    assert checkpoint is None
    operations.finish(operation, not_sent=True)


def test_terminal_local_status_cannot_release_an_unreconciled_remote_batch(app, tmp_path):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    service = _wire_fake(app, AmbiguousFakeBatchProvider())
    result = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")
    batch_id = result["prepared_batch_ids"][0]
    batch = service.batches.get(batch_id)
    service.jobs.cancel(str(batch["job_id"]))
    service.batches.update_batch(batch_id, status="failed")
    photo = service.photos.get_with_path(photo_id)
    operations = BillableOperationRepository(service.database)
    with pytest.raises(AnalysisReservationConflict):
        operations.begin(str(photo["sha256"]), "unrelated-plan")
    with pytest.raises(BatchLifecycleError) as retry_error:
        service.retry_failed(batch_id, created_by="tester")
    assert retry_error.value.code == "BATCH-RESERVATION-CONFLICT"
    with service.database.session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM analysis_batch_retry_authorizations").fetchone()[0] == 0
    # A recorded operator confirmation that no remote Batch exists resolves
    # uncertainty; a terminal local status alone above did not.
    service.batches.update_batch(batch_id, abandon_confirmed_at=datetime.now(timezone.utc).isoformat(),
                                 remote_status="abandoned")
    operation, _ = operations.begin(str(photo["sha256"]), "unrelated-plan")
    operations.finish(operation, not_sent=True)


@pytest.mark.parametrize("has_receipt", [False, True])
def test_confirmed_unsubmitted_batch_attempt_is_not_paid_but_receipt_still_holds(app, tmp_path, has_receipt):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    service = _wire_fake(app, FakeBatchProvider())
    batch_id = service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")["batch_ids"][0]
    batch = service.batches.get(batch_id)
    assert batch["submitted_at"]
    service.jobs.cancel(str(batch["job_id"]))
    # A submission-attempt timestamp also exists after a definite HTTP rejection.
    # It is not proof of model processing when no remote identity/receipt exists.
    service.batches.update_batch(batch_id, status="failed", remote_batch_id=None, remote_status="failed")
    if has_receipt:
        service.batches.update_item(str(service.batches.items(batch_id)[0]["id"]),
                                    raw_response_json='{"id":"durable-paid-response"}')
    photo = service.photos.get_with_path(photo_id)
    operations = BillableOperationRepository(service.database)
    if has_receipt:
        with pytest.raises(AnalysisReservationConflict):
            operations.begin(str(photo["sha256"]), "another-plan")
    else:
        operation, _ = operations.begin(str(photo["sha256"]), "another-plan")
        operations.finish(operation, not_sent=True)


def test_completed_single_checkpoint_can_still_be_reused_while_batch_owns_bytes(app, tmp_path):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    service = _wire_fake(app, FakeBatchProvider())
    photo = service.photos.get_with_path(photo_id)
    operations = BillableOperationRepository(service.database)
    operation, _ = operations.begin(str(photo["sha256"]), "already-paid")
    response = ProviderResponse(json.dumps(valid_result()), Usage(100, 20))
    operations.save_response(operation, response)
    operations.finish(operation)
    # Existing paid evidence is safe to replay without a network call even if
    # an older queued Batch still owns the same bytes.
    service.jobs.create(kind="analysis_batch", name="queued", strategy="single", settings={},
                        created_by=None, photo_ids=[photo_id])
    assert operations.check_retry(str(photo["sha256"]), "already-paid", reuse_completed=True)
    replayed_id, replayed = operations.begin(str(photo["sha256"]), "already-paid", reuse_completed=True)
    assert replayed_id == operation and replayed == response


def _seed_candidate_metadata(app, tmp_path, count, *, exif_bytes=0, verified=False):
    """Candidate discovery uses metadata/stat only; no decoder or model call."""
    root = tmp_path / "candidate-library"
    root.mkdir()
    library = app.extensions["inktime_photo_repository"].ensure_library("candidate fixtures", root)
    exif = json.dumps({"Software": "camera", "UserComment": "x" * exif_bytes})
    now = datetime.now(timezone.utc).isoformat()
    records = []
    for index in range(count):
        relative = f"memory-{index:06d}.jpg"
        payload = relative.encode() if verified else b"candidate discovery fixture"
        (root / relative).write_bytes(payload)
        digest = sha256(payload).hexdigest() if verified else f"{index + 1:064x}"
        records.append((f"candidate-{index:06d}", library, relative, digest,
                        exif, float(index % 3), now, now))
    with app.extensions["inktime_database"].transaction() as connection:
        connection.executemany(
            "INSERT INTO photos(id,library_id,relative_path,sha256,exif_json,local_candidate_score,created_at,updated_at,"
            "status,local_features_status,metadata_status,width,height,file_size,format,camera_make,blur_score,contrast,"
            "overexposed_ratio,underexposed_ratio,screenshot_likelihood) "
            "VALUES (?,?,?,?,?,?,?,?,'preprocessed','complete','complete',900,600,500000,'JPEG','Camera',500,40,0,0,0)",
            records,
        )
    return [record[0] for record in records]


def test_large_exif_candidate_discovery_has_bounded_memory(app, tmp_path):
    photo_ids = _seed_candidate_metadata(app, tmp_path, 1536, exif_bytes=48 * 1024)
    service = _wire_fake(app, FakeBatchProvider())
    plan, analysis_fp, model = service._plan()
    tracemalloc.start()
    try:
        candidates, skipped, _ = service._candidate_rows(
            scope="all_eligible_missing_analysis", analysis_fingerprint=analysis_fp,
            provider_id="fake-batch", model=model, plan=plan, photo_ids=None, sample_count=100,
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    expected = sorted(photo_ids, key=lambda photo_id: (-(int(photo_id.rsplit("-", 1)[-1]) % 3), photo_id))
    assert [item["photo"]["id"] for item in candidates] == expected
    assert skipped["sha_duplicates"] == 0
    assert peak < 48 * 1024 * 1024


def test_batch_cache_does_not_apply_after_unscanned_replacement(app, tmp_path, monkeypatch):
    _seed_candidate_metadata(app, tmp_path, 1, verified=True)
    fake = CountingBatchProvider()
    service = _wire_fake(app, fake)
    plan, analysis_fp, model = service._plan()
    (tmp_path / "candidate-library" / "memory-000000.jpg").write_bytes(b"replacement")
    monkeypatch.setattr(service.photos, "batch_cache_page", lambda keys, **_kwargs: {
        key: {"result": valid_result(), "raw_json": json.dumps(valid_result())} for key in keys
    })
    candidates, skipped, _ = service._candidate_rows(
        scope="all_eligible_missing_analysis", analysis_fingerprint=analysis_fp,
        provider_id="fake-batch", model=model, plan=plan, photo_ids=None, sample_count=100, apply_cached=True,
    )
    assert candidates == [] and skipped["cache_hits"] == 0 and skipped["paid_operation_held"] == 1
    assert fake.create_calls == fake.upload_calls == 0
    with service.database.session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM photo_analysis").fetchone()[0] == 0


def test_paged_candidate_cache_application_cannot_skip_later_photos(app, tmp_path, monkeypatch):
    photo_ids = _seed_candidate_metadata(app, tmp_path, 260, verified=True)
    service = _wire_fake(app, FakeBatchProvider())
    plan, analysis_fp, model = service._plan()
    monkeypatch.setattr(service.photos, "batch_cache_page", lambda keys, **_kwargs: {
        key: {"result": valid_result(), "raw_json": json.dumps(valid_result())} for key in keys
    })
    candidates, skipped, _ = service._candidate_rows(
        scope="all_eligible_missing_analysis", analysis_fingerprint=analysis_fp,
        provider_id="fake-batch", model=model, plan=plan, photo_ids=None, sample_count=100, apply_cached=True,
    )
    assert candidates == [] and skipped["cache_hits"] == len(photo_ids)
    with service.database.session() as connection:
        assert connection.execute("SELECT COUNT(DISTINCT photo_id) FROM photo_analysis").fetchone()[0] == len(photo_ids)


def test_sample_candidate_pages_preserve_stable_sampling_order(app, tmp_path):
    photo_ids = _seed_candidate_metadata(app, tmp_path, 260)
    service = _wire_fake(app, FakeBatchProvider())
    plan, analysis_fp, model = service._plan()
    candidates, _, seed = service._candidate_rows(
        scope="sample", analysis_fingerprint=analysis_fp, provider_id="fake-batch", model=model,
        plan=plan, photo_ids=None, sample_count=200,
    )
    expected = sorted(photo_ids, key=lambda photo_id: sha256(f"{seed}:{photo_id}".encode()).hexdigest())[:200]
    assert [item["photo"]["id"] for item in candidates] == expected


def test_candidate_keyset_and_paid_content_fences_have_supporting_indexes(app, tmp_path):
    _seed_candidate_metadata(app, tmp_path, 260)
    service = _wire_fake(app, FakeBatchProvider())
    _, analysis_fp, _ = service._plan()
    query, base_parameters = service._base_candidate_sql(analysis_fingerprint=analysis_fp)
    with service.database.session() as connection:
        row = connection.execute("SELECT created_at FROM photos ORDER BY id LIMIT 1").fetchone()
        page_sql, parameters = service._candidate_page_query(
            query, base_parameters, seed=None,
            after=(-1.0, row["created_at"], "candidate-000010"), size=128,
        )
        details = " ".join(str(item[3]) for item in connection.execute("EXPLAIN QUERY PLAN " + page_sql, parameters))
        assert "idx_photos_analysis_page" in details
        assert "USE TEMP B-TREE FOR ORDER BY" not in details
        assert "idx_billable_content_state" in details
        assert connection.execute("PRAGMA index_info(idx_analysis_batch_items_fingerprint)").fetchone()[2] == "content_sha256"
        assert connection.execute("PRAGMA index_info(idx_job_items_photo_status)").fetchone()[2] == "photo_id"


@pytest.mark.parametrize("keep_remote_identity", [True, False])
def test_lost_batch_cache_and_analysis_never_authorize_another_paid_request(app, tmp_path, keep_remote_identity):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    batch_id = service.submit(scope="sample", sample_count=1, created_by="tester")["batch_ids"][0]
    service.poll_due(limit=10)
    service.import_batch(batch_id)
    with service.database.transaction() as connection:
        connection.execute("DELETE FROM photo_analysis")
        connection.execute("DELETE FROM ai_analysis_cache")
        connection.execute("DELETE FROM model_analysis_results")
    if not keep_remote_identity:
        service.batches.update_batch(batch_id, remote_batch_id=None, submitted_at=None)
    estimate = service.estimate(scope="manual_selection", photo_ids=[photo_id])
    assert estimate["candidate_count"] == 0 and estimate["paid_operation_held"] == 1
    with pytest.raises(BatchLifecycleError) as error:
        service.submit(scope="manual_selection", photo_ids=[photo_id], created_by="tester")
    assert error.value.code == "BATCH-PAID-OPERATION-HOLD"
    photo = service.photos.get_with_path(photo_id)
    with pytest.raises(AnalysisReservationConflict):
        BillableOperationRepository(service.database).begin(str(photo["sha256"]), "another-single-plan")
    assert fake.batch_counter == 1


def _mark_paid_batch_application_failed(service, batch_id):
    # Represent a paid response that failed application/schema validation. Its
    # immutable receipt must survive even though no usable application remains.
    with service.database.transaction() as connection:
        connection.execute("DELETE FROM photo_analysis")
        connection.execute("DELETE FROM ai_analysis_cache")
        connection.execute("DELETE FROM model_analysis_results")
    item = service.batches.items(batch_id)[0]
    service.batches.update_item(str(item["id"]), status="schema_invalid", error_code="schema_invalid")
    service.batches.update_batch(batch_id, status="completed_with_errors", remote_status="completed")
    return str(item["id"])


def test_failed_retry_cannot_change_account(app, tmp_path, monkeypatch):
    _prepare_photos(app, tmp_path, count=1)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    first = service.submit(scope="sample", sample_count=1, created_by="tester")["batch_ids"][0]
    service.poll_due(limit=10)
    service.import_batch(first)
    _mark_paid_batch_application_failed(service, first)
    identity = service.provider_service.identity_snapshot("fake-batch")
    monkeypatch.setattr(service.provider_service, "identity_snapshot",
                        lambda _: dict(identity, provider_account_fingerprint="different"))
    with pytest.raises(BatchLifecycleError) as error:
        service.retry_failed(first, created_by="tester")
    assert error.value.code == "BATCH-RETRY-IDENTITY"
    assert fake.batch_counter == 1


def test_explicit_failed_item_retries_keep_a_persistent_exact_ancestor_chain(app, tmp_path):
    _prepare_photos(app, tmp_path, count=1)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    first = service.submit(scope="sample", sample_count=1, created_by="tester")["batch_ids"][0]
    service.poll_due(limit=10)
    service.import_batch(first)
    first_item = _mark_paid_batch_application_failed(service, first)
    with pytest.raises(BatchLifecycleError):
        service.submit(scope="sample", sample_count=1, created_by="tester")
    second = service.retry_failed(first, created_by="tester")["batch_ids"][0]
    service.poll_due(limit=10)
    service.import_batch(second)
    second_item = _mark_paid_batch_application_failed(service, second)
    third_result = service.retry_failed(second, created_by="tester")
    assert len(third_result["batch_ids"]) == 1 and fake.batch_counter == 3
    with service.database.session() as connection:
        ancestors = connection.execute(
            "SELECT source_item_id FROM analysis_batch_retry_authorizations WHERE retry_job_id=?",
            (third_result["job_id"],),
        ).fetchall()
    assert {row[0] for row in ancestors} == {first_item, second_item}


def test_failed_item_retry_authorizes_no_successful_sibling(app, tmp_path):
    _prepare_photos(app, tmp_path, count=2)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    first = service.submit(scope="all_eligible_missing_analysis", created_by="tester")["batch_ids"][0]
    service.poll_due(limit=10)
    service.import_batch(first)
    first_item, sibling = service.batches.items(first)
    with service.database.transaction() as connection:
        connection.execute("DELETE FROM photo_analysis")
        connection.execute("DELETE FROM ai_analysis_cache")
        connection.execute("DELETE FROM model_analysis_results WHERE content_sha256=?", (first_item["content_sha256"],))
    service.batches.update_item(str(first_item["id"]), status="schema_invalid", error_code="schema_invalid")
    service.batches.update_batch(first, status="completed_with_errors", remote_status="completed")
    retried = service.retry_failed(first, created_by="tester")
    new_items = service.batches.items(retried["batch_ids"][0])
    assert [item["content_sha256"] for item in new_items] == [first_item["content_sha256"]]
    with service.database.session() as connection:
        authorized = connection.execute(
            "SELECT source_item_id FROM analysis_batch_retry_authorizations WHERE retry_job_id=?",
            (retried["job_id"],),
        ).fetchall()
    assert [row[0] for row in authorized] == [first_item["id"]]
    saved = service.submit(scope="manual_selection", photo_ids=[str(sibling["photo_id"])], created_by="tester")
    assert saved["batch_ids"] == [] and saved["cache_hits"] == 1


@pytest.mark.parametrize("other_operation", ["single_unknown", "batch_unknown", "unrelated_paid_batch"])
def test_failed_item_authorization_cannot_override_other_paid_or_unknown_operations(
    app, tmp_path, monkeypatch, other_operation
):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    first = service.submit(scope="sample", sample_count=1, created_by="tester")["batch_ids"][0]
    service.poll_due(limit=10)
    service.import_batch(first)
    _mark_paid_batch_application_failed(service, first)
    photo = service.photos.get_with_path(photo_id)

    def add_other_batch():
        service.batches.create_with_items(
            {"id": "unrelated-batch", "provider_id": "fake-batch", "model": "another-model",
             "endpoint": "/v1/chat/completions", "analysis_fingerprint": "unrelated-plan",
             "status": "submission_unknown" if other_operation == "batch_unknown" else "completed_with_errors",
             "estimated_cost": 0.1},
            [{"id": "unrelated-item", "photo_id": photo_id, "custom_id": "unrelated-custom-id",
              "content_sha256": photo["sha256"], "analysis_fingerprint": "unrelated-plan",
              "vision_request_fingerprint": "unrelated-plan", "vision_input_spec_json": "{}", "estimated_cost": 0.1}],
        )
        if other_operation != "batch_unknown":
            service.batches.update_item("unrelated-item", status="schema_invalid", raw_response_json='{"paid":true}')
            service.batches.update_batch("unrelated-batch", remote_status="completed")

    if other_operation == "single_unknown":
        # A legacy or externally interrupted single operation has no Job lease.
        # The retry grant for the old Batch must never authorize this unknown call.
        with service.database.transaction() as connection:
            connection.execute(
                "INSERT INTO billable_operations(id,content_sha256,request_fingerprint,state,created_at,updated_at) "
                "VALUES ('other-single',?,'other-provider-plan','started',datetime('now'),datetime('now'))",
                (photo["sha256"],),
            )
        with pytest.raises(BatchLifecycleError) as error:
            service.retry_failed(first, created_by="tester")
        assert error.value.code == "BATCH-PAID-OPERATION-HOLD"
    elif other_operation == "unrelated_paid_batch":
        add_other_batch()
        with pytest.raises(BatchLifecycleError) as error:
            service.retry_failed(first, created_by="tester")
        assert error.value.code == "BATCH-PAID-OPERATION-HOLD"
    else:
        # Arrive after candidate evaluation to exercise the final submission
        # fence, where a bound retry grant already exists for the original item.
        create_job = service.jobs.create

        def other_unknown_after_preview(*args, **kwargs):
            job_id = create_job(*args, **kwargs)
            add_other_batch()
            return job_id

        monkeypatch.setattr(service.jobs, "create", other_unknown_after_preview)
        result = service.retry_failed(first, created_by="tester")
        assert result["batch_ids"] == []
        assert service.batches.get(result["prepared_batch_ids"][0])["last_error_code"] == "BATCH-PAID-OPERATION-HOLD"
    assert fake.batch_counter == 1



def test_batch_accepts_same_fenced_json_as_realtime_without_new_request(app, tmp_path, monkeypatch):
    _prepare_photos(app, tmp_path, count=1)
    fake = FakeBatchProvider()
    service = _wire_fake(app, fake)
    submitted = service.submit(scope="sample", sample_count=1)
    batch_id = submitted["batch_ids"][0]
    download = fake.download_file_content
    def fenced(file_id, destination):
        path = download(file_id, destination)
        lines = [json.loads(line) for line in path.read_text().splitlines()]
        for line in lines:
            message = line["response"]["body"]["choices"][0]["message"]
            message["content"] = "```json\n" + message["content"] + "\n```"
        path.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
        return path
    monkeypatch.setattr(fake, "download_file_content", fenced)
    service.poll_due(limit=10)
    assert service.import_batch(batch_id)["success"] == 1
    assert fake.batch_counter == 1


def test_legacy_null_phase_lease_cannot_be_extended_by_poll_heartbeat(app):
    service = app.extensions["inktime_batch_analysis_service"]
    assert service._phase_is_stale({"phase_started_at": None,
        "created_at": (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat()})


def test_cancelled_parent_job_cannot_split_another_shard(app, tmp_path):
    _prepare_photos(app, tmp_path, count=1)
    service = _wire_fake(app, FakeBatchProvider())
    batch_id = service.submit(scope="sample", sample_count=1, created_by="tester")["batch_ids"][0]
    batch = service.batches.get(batch_id)
    with service.database.transaction() as connection:
        connection.execute("UPDATE analysis_batches SET status='preparing' WHERE id=?", (batch_id,))
        connection.execute("UPDATE jobs SET status='cancelled' WHERE id=?", (batch["job_id"],))
        item = connection.execute("SELECT id FROM analysis_batch_items WHERE batch_id=? LIMIT 1", (batch_id,)).fetchone()[0]
    with pytest.raises(ValueError, match="準備已停止"):
        service.batches.create_child_batch(batch_id, "must-not-exist", [item], local_input_path="unused", total_items=1)
    assert service.batches.get("must-not-exist") is None


def test_identical_batch_lines_preserve_each_file_occurrence(app, tmp_path):
    from inktime.app.repositories.batch_result_staging import BatchResultStore
    _prepare_photos(app, tmp_path, count=1)
    service = _wire_fake(app, FakeBatchProvider())
    batch_id = service.submit(scope="sample", sample_count=1, created_by="tester")["batch_ids"][0]
    with BatchResultStore(service.database, batch_id) as store:
        store.save_raw(b'{"custom_id":"same"}', source_file="file-a", line_number=1)
        store.save_raw(b'{"custom_id":"same"}', source_file="file-a", line_number=2)
        store.save_raw(b'{"custom_id":"same"}', source_file="file-a", line_number=2)
    with service.database.session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM batch_result_raw WHERE batch_id=?", (batch_id,)).fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM batch_result_occurrences WHERE batch_id=?", (batch_id,)).fetchone()[0] == 2


def test_batch_estimate_counts_byte_bound_and_reports_sampling_limits(app):
    service = app.extensions["inktime_batch_analysis_service"]
    # No filesystem or provider activity is needed to check the estimate contract.
    from unittest.mock import patch
    with patch.object(service, "_batch_limits", return_value=(500, 700000)):
        estimate = service._estimate_candidates(
            candidates=[{}] * 5, skipped={"cache_hits": 0, "sha_duplicates": 0, "never_upload_excluded": 0, "confirmed_screenshot_excluded": 0},
            scope="sample", sample_seed="seed", model="model", analysis_fingerprint="fp", provider_id="missing")
    assert estimate["estimated_jsonl_bytes"] == 1750000
    assert estimate["estimated_shard_count"] == 3
    assert "100000" in estimate["estimate_scope_note"]


def test_upload_receipt_survives_local_completion_failure(app, tmp_path, monkeypatch):
    _prepare_photos(app, tmp_path, count=1)
    fake = CountingBatchProvider()
    service = _wire_fake(app, fake)

    def fail_save(*args, **kwargs):
        raise OSError("temporary local write failure")

    monkeypatch.setattr(service.batches, "complete_upload", fail_save)
    result = service.submit(scope="sample", sample_count=1, created_by="tester")
    batch = service.batches.get(result["prepared_batch_ids"][0])
    assert batch["status"] == "cleanup_pending"
    assert batch["cleanup_final_action"] == "fail"
    assert batch["input_file_id"] == "file-counted"
    assert fake.upload_calls == 1 and fake.create_calls == 0


@pytest.mark.parametrize("receipt", [{}, {"id": "wrong", "deleted": True},
                                     {"id": "file-test", "deleted": False},
                                     {"id": "file-test", "deleted": 1}])
def test_file_deletion_requires_matching_affirmative_receipt(receipt):
    from unittest.mock import Mock
    from inktime.app.providers.openai_compatible import OpenAICompatibleProvider, ProviderHTTPError

    provider = Mock()
    provider._json_response.return_value = receipt
    with pytest.raises(ProviderHTTPError, match="無法確認"):
        OpenAICompatibleProvider.delete_remote_file(provider, "file-test")


def test_poll_cannot_claim_while_sender_is_alive_after_lease_expiry(app, monkeypatch):
    _insert_batch(app, "slow-post", "in_progress")
    service = _wire_fake(app, CountingBatchProvider())
    claims = []
    monkeypatch.setattr(service.batches, "claim_poll", lambda *args: claims.append(args) or False)
    with service.database.operation_lock(service._submission_lock_name("slow-post")):
        service.poll_due(limit=1)
        assert not claims
    service.poll_due(limit=1)
    assert claims[0][0] == "slow-post"


@pytest.mark.parametrize("reason", ["screenshot", "explicit_nudity", "sexualized_content", "adult_media_cover"])
def test_display_exclusion_can_use_batch_without_price(app, tmp_path, reason):
    photo_id = _prepare_photos(app, tmp_path, count=1)[0]
    fake = CountingBatchProvider()
    service = _wire_fake(app, fake)
    with service.database.transaction() as connection:
        connection.execute("DELETE FROM model_pricing WHERE provider_id='fake-batch'")
        connection.execute(
            "UPDATE photos SET eligible=0,exclusion_status='auto_excluded',reject_reason=?,"
            "screenshot_likelihood=? WHERE id=?", (reason, int(reason == "screenshot"), photo_id),
        )
    result = service.submit(scope="sample", sample_count=1, created_by="tester")
    assert len(result["batch_ids"]) == fake.upload_calls == fake.create_calls == 1
    with service.database.session() as connection:
        assert connection.execute("SELECT eligible FROM photos WHERE id=?", (photo_id,)).fetchone()[0] == 0
        amount = connection.execute("SELECT amount FROM budget_reservations WHERE state='active'").fetchone()[0]
    assert amount == pytest.approx(float(service.settings.get("budget.unknown_request_reserve")))


def test_slow_batch_poll_keeps_ownership_past_provider_timeout(app, monkeypatch):
    from inktime.app.repositories import analysis_batches

    _insert_batch(app, "slow-poll", "in_progress")
    service = _wire_fake(app, CountingBatchProvider())
    claim_poll = service.batches.claim_poll
    monkeypatch.setattr(service.providers, "get", lambda _provider_id: {"timeout_seconds": 600})
    competing_claims = []

    def observe_claim(batch_id, owner, lease_until, version):
        started_at = datetime.now(timezone.utc)
        assert datetime.fromisoformat(lease_until) - started_at > timedelta(seconds=600)
        assert claim_poll(batch_id, owner, lease_until, version)
        later = started_at + timedelta(seconds=600)
        with monkeypatch.context() as patch:
            patch.setattr(analysis_batches, "utc_now", lambda: later.isoformat())
            competing_claims.append(claim_poll(batch_id, "other-process", lease_until, version + 1))
        service.batches.release_side_effect_claim(batch_id, owner)
        return False  # Stop before an outbound poll in this repository test.

    monkeypatch.setattr(service.batches, "claim_poll", observe_claim)
    service.poll_due(limit=1)
    assert competing_claims == [False]
