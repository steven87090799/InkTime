from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from inktime.app.core.idempotency import request_fingerprint, scoped_idempotency_key
from inktime.app.domain.jobs.failure_policy import FailureClass, classify_codes
from inktime.app.repositories.jobs import JobRepository, PreviewCapacityError
from inktime.app.services.jobs import JobService
from inktime.app.workers.job_worker import BoundedJobWorker


def add_photos(app, count: int) -> list[str]:
    database = app.extensions["inktime_database"]
    now = datetime.now(timezone.utc).isoformat()
    library_id = str(uuid4())
    photo_ids = [str(uuid4()) for _ in range(count)]
    with database.session() as connection:
        connection.execute(
            "INSERT INTO libraries(id,name,root_path,created_at,updated_at) VALUES (?,?,?,?,?)",
            (library_id, "測試相簿", "/photos", now, now),
        )
        connection.executemany(
            """
            INSERT INTO photos(id,library_id,relative_path,status,created_at,updated_at)
            VALUES (?,?,?,'discovered',?,?)
            """,
            [(photo_id, library_id, f"{index}.jpg", now, now) for index, photo_id in enumerate(photo_ids)],
        )
    return photo_ids


@pytest.mark.parametrize("settings", [
    {"concurrency": "bad"}, {"concurrency": True}, {"concurrency": {}},
    {"max_attempts": -1}, {"max_retries": 11},
    {"retry_interval_seconds": 0}, {"timeout_seconds": 86401}, [],
])
def test_job_api_rejects_invalid_worker_settings_without_writes(client, app, settings):
    from tests.conftest import create_admin, csrf, login

    create_admin(app)
    login(client)
    response = client.post(
        "/api/v1/jobs", json={"strategy": "local", "settings": settings},
        headers={"X-CSRF-Token": csrf(client)},
    )
    assert response.status_code == 400
    assert "JOB-001" in response.get_json()["message"]
    with app.extensions["inktime_database"].session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM job_items").fetchone()[0] == 0


def test_forced_paid_recompute_requires_explicit_additional_cost_acceptance(client, app):
    from tests.conftest import create_admin, csrf, login

    app.extensions["inktime_settings_repository"].update(
        "analysis.execution_mode", "local_with_manual_ai", changed_by="test", source_ip="test"
    )
    create_admin(app)
    login(client)
    photo_ids = add_photos(app, 1)
    payload = {"strategy": "single", "photo_ids": photo_ids, "force_recompute": True}
    headers = {"X-CSRF-Token": csrf(client)}
    for acceptance in (None, False, "true"):
        response = client.post("/api/v1/jobs", json={**payload, "accept_additional_cost": acceptance}, headers=headers)
        assert response.status_code == 400
        assert response.json["error_code"] == "VLM-RECOMPUTE-CONFIRM"
    with app.extensions["inktime_database"].session() as connection:
        assert connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM api_usage").fetchone()[0] == 0


def create_job(
    app,
    count: int = 10,
    *,
    dedupe_key: str | None = None,
    request_fingerprint_value: str | None = None,
):
    photo_ids = add_photos(app, count)
    service: JobService = app.extensions["inktime_job_service"]
    job_id = service.create_analysis_job(
        name="測試工作",
        strategy="local",
        settings={},
        created_by="tester",
        budget_limit=None,
        photo_ids=iter(photo_ids),
        dedupe_key=dedupe_key,
        request_fingerprint=request_fingerprint_value,
    )
    return service, app.extensions["inktime_job_repository"], job_id


def test_request_level_idempotency_ledger_is_atomic_replayable_and_conflict_safe(app):
    repository = app.extensions["inktime_job_repository"]
    scope = scoped_idempotency_key("test-ledger", "tester", "same-key")
    first = repository.reserve_idempotent_request(
        scope, "fingerprint-a", {"batches": [{"group": "a", "photo_ids": ["photo-a"]}]}
    )
    assert first["status"] == "in_progress"

    concurrent_scope = scoped_idempotency_key("test-ledger", "tester", "concurrent-key")
    with ThreadPoolExecutor(max_workers=2) as pool:
        concurrent = list(
            pool.map(
                lambda _index: repository.reserve_idempotent_request(
                    concurrent_scope, "fingerprint-c", {"batches": []}
                ),
                range(2),
            )
        )
    assert {row["status"] for row in concurrent} == {"in_progress"}
    assert sum(bool(row["reservation_owner"]) for row in concurrent) == 1
    with app.extensions["inktime_database"].session() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM idempotency_requests WHERE scope_key=?", (concurrent_scope,)
        ).fetchone()[0] == 1

    empty_scope = scoped_idempotency_key("test-ledger", "tester", "empty-reservation")
    owner = repository.reserve_idempotent_request(empty_scope, "fingerprint-empty")
    follower = repository.reserve_idempotent_request(empty_scope, "fingerprint-empty")
    assert owner["reservation_owner"] is True
    assert follower["reservation_owner"] is False
    assert follower["request_snapshot_json"] == "{}"
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            "UPDATE idempotency_requests SET reservation_expires_at=? WHERE scope_key=?",
            ("2000-01-01T00:00:00+00:00", empty_scope),
        )
    takeover = repository.reserve_idempotent_request(empty_scope, "fingerprint-empty")
    assert takeover["reservation_owner"] is True
    assert takeover["reservation_token"] != owner["reservation_token"]
    assert not repository.renew_idempotent_request(
        empty_scope,
        "fingerprint-empty",
        owner["reservation_token"],
    )
    with pytest.raises(ValueError, match="IDEMPOTENCY_RESERVATION_LOST"):
        repository.freeze_idempotent_request(
            empty_scope,
            "fingerprint-empty",
            owner["reservation_token"],
            {"analysis_spec": {}, "batches": []},
        )

    with pytest.raises(ValueError, match="IDEMPOTENCY_RESERVATION_LOST"):
        repository.complete_idempotent_request(
            empty_scope, "fingerprint-empty", {}, reservation_token=owner["reservation_token"]
        )
    completed = repository.complete_idempotent_request(
        scope,
        "fingerprint-a",
        {"jobs": [{"id": "job-a"}], "queued": 1, "batch_by": "folder"},
        reservation_token=first["reservation_token"],
    )
    assert completed["status"] == "completed"
    replay = repository.reserve_idempotent_request(scope, "fingerprint-a", {"batches": []})
    assert replay["response_json"] == completed["response_json"]
    with pytest.raises(ValueError, match="IDEMPOTENCY_CONFLICT"):
        repository.reserve_idempotent_request(scope, "fingerprint-b", {"batches": []})
    with app.extensions["inktime_database"].session() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM idempotency_requests WHERE scope_key=?", (scope,)
        ).fetchone()[0] == 1


def test_pause_resume_cancel_state_machine(app):
    service, repository, job_id = create_job(app, 3)
    service.start(job_id)
    service.pause(job_id)
    worker = BoundedJobWorker(repository, lambda item: {"ok": True})
    worker.run_job(job_id)
    assert repository.get(job_id)["status"] == "paused"
    service.resume(job_id)
    worker.run_job(job_id)
    assert repository.get(job_id)["status"] == "completed"

    _, repository, cancelled_id = create_job(app, 3)
    service.start(cancelled_id)
    service.cancel(cancelled_id)
    called = 0

    def processor(item):
        nonlocal called
        called += 1
        return {}

    BoundedJobWorker(repository, processor).run_job(cancelled_id)
    assert called == 0
    assert repository.get(cancelled_id)["status"] == "cancelled"


def test_pause_without_claimed_item_transitions_directly_to_paused(app):
    service, repository, job_id = create_job(app, 2)
    service.start(job_id)

    service.pause(job_id)

    assert repository.get(job_id)["status"] == "paused"
    assert repository.claim(job_id, "late-worker", 1) == []


def test_pause_with_active_item_waits_for_completion_and_stops_new_claims(app):
    service, repository, job_id = create_job(app, 2)
    service.start(job_id)
    claimed = repository.claim(job_id, "worker-a", 1)
    assert len(claimed) == 1
    item_id = str(claimed[0]["id"])

    service.pause(job_id)

    assert repository.get(job_id)["status"] == "pausing"
    assert repository.claim(job_id, "worker-b", 1) == []
    assert repository.can_commit_item(
        job_id,
        item_id,
        "worker-a",
        str(claimed[0]["idempotency_key"]),
    )
    assert repository.complete_item(job_id, item_id, {"ok": True}, worker_id="worker-a")
    assert repository.acknowledge_pause(job_id)
    assert repository.get(job_id)["status"] == "paused"


def test_pause_rejects_pending_paused_and_terminal_jobs(app):
    service, repository, job_id = create_job(app, 1)
    with pytest.raises(ValueError, match="目前狀態無法暫停"):
        service.pause(job_id)

    service.start(job_id)
    service.pause(job_id)
    with pytest.raises(ValueError, match="目前狀態無法暫停"):
        service.pause(job_id)

    service.resume(job_id)
    BoundedJobWorker(repository, lambda item: {"ok": True}).run_job(job_id)
    with pytest.raises(ValueError, match="目前狀態無法暫停"):
        service.pause(job_id)


def test_failed_thread_dispatch_returns_entire_unstarted_claim(app, monkeypatch):
    service, repository, job_id = create_job(app, 3)
    service.start(job_id)
    calls = []
    worker = BoundedJobWorker(repository, calls.append, concurrency=3)

    def fail_submit(*args, **kwargs):
        raise RuntimeError("no threads available")

    monkeypatch.setattr("inktime.app.workers.job_worker.ThreadPoolExecutor.submit", fail_submit)
    worker.run_job(job_id)
    assert not calls
    items = repository.list_items(job_id)
    assert len(items) == 3
    assert all(row["status"] == "pending" and row["attempts"] == 0 for row in items)


def test_worker_never_submits_all_items_at_once(app):
    service, repository, job_id = create_job(app, 250)
    service.start(job_id)
    worker = BoundedJobWorker(
        repository, lambda item: {"photo_id": item["photo_id"]}, concurrency=4, queue_multiplier=2
    )
    worker.run_job(job_id)
    assert worker.max_observed_futures <= 8
    job = repository.get(job_id)
    assert job["status"] == "completed"
    assert job["completed_items"] == 250


def test_completed_item_records_actual_processing_stage(app):
    service, repository, job_id = create_job(app, 1)
    service.start(job_id)
    BoundedJobWorker(repository, lambda item: {"stage": "prefilter", "saved_tokens": True}).run_job(job_id)

    item = repository.list_items(job_id)[0]
    assert item["status"] == "completed"
    assert item["stage"] == "prefilter"


def test_missing_source_is_dead_lettered_and_job_reaches_terminal_state(app):
    service, repository, job_id = create_job(app, 1)
    service.start(job_id)

    def missing_source(_item):
        raise FileNotFoundError("source missing")

    BoundedJobWorker(repository, missing_source, max_attempts=5).run_job(job_id)

    item = repository.list_items(job_id)[0]
    job = repository.get(job_id)
    assert item["status"] == "failed"
    assert item["error_code"] == "JOB-SOURCE-MISSING"
    assert item["attempts"] == 1
    assert job["status"] == "completed_with_errors"

    reloaded = JobRepository(app.extensions["inktime_database"])
    persisted_codes = reloaded.failure_codes(job_id)
    assert persisted_codes == ["JOB-SOURCE-MISSING"]
    assert classify_codes(persisted_codes) == FailureClass.TERMINAL_NO_RETRY
    reloaded.recover_stale()
    assert reloaded.list_items(job_id)[0]["status"] == "failed"


def test_stale_running_items_are_recovered_after_restart(app):
    service, repository, job_id = create_job(app, 1)
    service.start(job_id)
    claimed = repository.claim(job_id, "dead-worker", 1, lease_seconds=300)
    assert claimed
    expired = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    with app.extensions["inktime_database"].session() as connection:
        connection.execute("UPDATE job_items SET lease_until=? WHERE id=?", (expired, claimed[0]["id"]))
    assert repository.recover_stale() == 1
    BoundedJobWorker(repository, lambda item: {"recovered": True}).run_job(job_id)
    assert repository.get(job_id)["status"] == "completed"


def test_item_completion_and_failure_require_current_worker_ownership(app):
    service, repository, job_id = create_job(app, 1)
    service.start(job_id)
    claimed = repository.claim(job_id, "worker-a", 1)
    item_id = str(claimed[0]["id"])

    assert not repository.complete_item(job_id, item_id, {"wrong": True}, worker_id="worker-b")
    assert not repository.fail_item(
        job_id,
        item_id,
        "JOB-003",
        "stale worker",
        max_attempts=1,
        worker_id="worker-b",
    )
    assert repository.list_items(job_id)[0]["status"] == "running"
    assert repository.complete_item(job_id, item_id, {"ok": True}, worker_id="worker-a")


def test_stale_recovery_dead_letters_after_bounded_attempts(app):
    service, repository, job_id = create_job(app, 1)
    service.start(job_id)
    claimed = repository.claim(job_id, "dead-worker", 1)
    expired = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            "UPDATE job_items SET attempts=5,lease_until=? WHERE id=?",
            (expired, claimed[0]["id"]),
        )

    assert repository.recover_stale() == 1
    item = repository.list_items(job_id)[0]
    assert item["status"] == "failed"
    assert item["error_code"] == "WORKER_CRASH"


def test_recover_stale_does_not_take_writer_lock_without_candidates(app):
    database = app.extensions["inktime_database"]
    before = int(database.observability()["writer_lock_acquisitions"])

    assert app.extensions["inktime_job_repository"].recover_stale() == 0

    after = int(database.observability()["writer_lock_acquisitions"])
    assert after == before


def test_failed_items_can_be_retried(app):
    service, repository, job_id = create_job(app, 1)
    service.start(job_id)
    worker = BoundedJobWorker(
        repository, lambda item: (_ for _ in ()).throw(RuntimeError("失敗")), max_attempts=1
    )
    worker.run_job(job_id)
    assert repository.get(job_id)["status"] == "completed_with_errors"
    assert service.retry_failed(job_id) == 1
    service.start(job_id)
    BoundedJobWorker(repository, lambda item: {"ok": True}).run_job(job_id)
    assert repository.get(job_id)["status"] == "completed"


def test_empty_retry_after_real_finalizer_failure_preserves_terminal_job(client, app):
    from tests.conftest import create_admin, csrf, login
    create_admin(app)
    login(client)
    service, repository, job_id = create_job(app, 1)
    service.start(job_id)
    item = repository.claim(job_id, "fixture-worker", 1)[0]
    repository.complete_item(job_id, str(item["id"]), {"status": "completed"}, worker_id="fixture-worker")
    def broken_finalizer(connection, identifier, status):
        raise RuntimeError("fixture finalizer failure")
    assert repository.finalize_if_done(job_id, finalizer=broken_finalizer)
    before = dict(repository.get(job_id))
    items = repository.list_items(job_id)
    assert before["status"] == "completed_with_errors" and before["failed_items"] == 0
    response = client.post(f"/api/v1/jobs/{job_id}/retry-failed", json={}, headers={"X-CSRF-Token": csrf(client)})
    assert response.status_code == 409
    assert dict(repository.get(job_id)) == before
    assert repository.list_items(job_id) == items


def test_retry_failed_does_not_revive_running_or_cancelled_jobs(app):
    service, repository, running_id = create_job(app, 1)
    service.start(running_id)
    assert service.retry_failed(running_id) == 0
    assert repository.get(running_id)["status"] == "running"

    _, repository, cancelled_id = create_job(app, 1)
    service.start(cancelled_id)
    service.cancel(cancelled_id)
    assert service.retry_failed(cancelled_id) == 0
    assert repository.get(cancelled_id)["status"] == "cancelled"


@pytest.mark.parametrize("owner_kind", ["analysis", "analysis_batch"])
def test_retry_failed_reacquires_reservations_atomically(app, owner_kind):
    from inktime.app.repositories.analysis_reservations import AnalysisReservationConflict

    service, repository, job_id = create_job(app, 2)
    with app.extensions["inktime_database"].session() as connection:
        connection.execute("UPDATE jobs SET status='completed_with_errors',failed_items=2 WHERE id=?", (job_id,))
        connection.execute("UPDATE job_items SET status='failed',error_code='VLM-TEST' WHERE job_id=?", (job_id,))
    photo_id = repository.list_items(job_id)[0]["photo_id"]
    owner = repository.create(
        kind=owner_kind, name="new owner", strategy="single", settings={}, created_by=None,
        photo_ids=[photo_id], analysis_fingerprint="new-plan",
    )
    before_job = dict(repository.get(job_id))
    before_items = [dict(item) for item in repository.list_items(job_id)]
    with pytest.raises(AnalysisReservationConflict):
        service.retry_failed(job_id)
    assert dict(repository.get(job_id)) == before_job
    assert [dict(item) for item in repository.list_items(job_id)] == before_items
    repository.cancel(owner)
    assert service.retry_failed(job_id) == 2
    with pytest.raises(AnalysisReservationConflict):
        repository.create(
            kind=owner_kind, name="racing owner", strategy="single", settings={}, created_by=None,
            photo_ids=[photo_id],
        )


def test_retry_and_new_batch_cannot_acquire_the_same_photo(app):
    import threading
    from inktime.app.repositories.analysis_reservations import AnalysisReservationConflict

    service, repository, job_id = create_job(app, 1)
    with app.extensions["inktime_database"].session() as connection:
        connection.execute("UPDATE jobs SET status='completed_with_errors',failed_items=1 WHERE id=?", (job_id,))
        connection.execute("UPDATE job_items SET status='failed' WHERE job_id=?", (job_id,))
    photo_id = repository.list_items(job_id)[0]["photo_id"]
    barrier = threading.Barrier(2)

    def acquire(action):
        barrier.wait(timeout=5)
        try:
            if action == "retry":
                return service.retry_failed(job_id) == 1
            return bool(repository.create(
                kind="analysis_batch", name="new Batch", strategy="single", settings={},
                created_by=None, photo_ids=[photo_id],
            ))
        except AnalysisReservationConflict:
            return False

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(acquire, ["retry", "batch"]))
    assert sum(results) == 1
    with app.extensions["inktime_database"].session() as connection:
        owners = connection.execute(
            "SELECT COUNT(*) FROM job_items WHERE photo_id=? AND status='pending'", (photo_id,),
        ).fetchone()[0]
    assert owners == 1


def test_explicit_analysis_idempotency_key_reuses_terminal_job(app):
    dedupe_key = scoped_idempotency_key("analysis", "tester", "test-key")
    request_fp = request_fingerprint({"name": "測試工作", "strategy": "local", "settings": {}})
    service, repository, first_id = create_job(
        app, 1, dedupe_key=dedupe_key, request_fingerprint_value=request_fp
    )
    with app.extensions["inktime_database"].session() as connection:
        connection.execute("UPDATE jobs SET status='completed',completed_at=? WHERE id=?", (datetime.now(timezone.utc).isoformat(), first_id))
    replay_id = service.create_analysis_job(
        name="測試工作",
        strategy="local",
        settings={},
        created_by="tester",
        budget_limit=None,
        photo_ids=[],
        dedupe_key=dedupe_key,
        request_fingerprint=request_fp,
    )
    assert replay_id == first_id

    with pytest.raises(ValueError, match="IDEMPOTENCY_CONFLICT"):
        service.create_analysis_job(
            name="測試工作",
            strategy="local",
            settings={"different": True},
            created_by="tester",
            budget_limit=None,
            photo_ids=[],
            dedupe_key=dedupe_key,
            request_fingerprint=request_fingerprint({"different": True}),
        )

    other_actor_key = scoped_idempotency_key("analysis", "other-user", "test-key")
    other_actor_id = service.create_analysis_job(
        name="另一位使用者的工作",
        strategy="local",
        settings={},
        created_by="other-user",
        budget_limit=None,
        photo_ids=add_photos(app, 1),
        dedupe_key=other_actor_key,
        request_fingerprint=request_fp,
    )
    assert other_actor_id != first_id


def test_legacy_idempotency_row_binds_first_replay_fingerprint(app):
    dedupe_key = scoped_idempotency_key("analysis", "legacy-tester", "legacy-key")
    service, _repository, first_id = create_job(app, 1, dedupe_key=dedupe_key)
    request_fp = request_fingerprint({"name": "legacy", "strategy": "local", "settings": {}})

    replay_id = service.create_analysis_job(
        name="legacy",
        strategy="local",
        settings={},
        created_by="legacy-tester",
        budget_limit=None,
        photo_ids=[],
        dedupe_key=dedupe_key,
        request_fingerprint=request_fp,
    )

    assert replay_id == first_id
    with app.extensions["inktime_database"].session() as connection:
        row = connection.execute("SELECT request_fingerprint FROM jobs WHERE id=?", (first_id,)).fetchone()
    assert row["request_fingerprint"] == request_fp
    with pytest.raises(ValueError, match="IDEMPOTENCY_CONFLICT"):
        service.create_analysis_job(
            name="legacy-different",
            strategy="local",
            settings={},
            created_by="legacy-tester",
            budget_limit=None,
            photo_ids=[],
            dedupe_key=dedupe_key,
            request_fingerprint=request_fingerprint({"different": True}),
        )


def test_scheduled_retry_wait_is_persisted_and_not_claimed_early(app):
    service, repository, job_id = create_job(app, 1)
    service.start(job_id)
    claimed = repository.claim(job_id, "scheduled-worker", 1)
    assert claimed

    repository.fail_item(
        job_id,
        str(claimed[0]["id"]),
        "NETWORK_TIMEOUT",
        "temporary outage",
        max_attempts=2,
        retry_interval_seconds=600,
        worker_id="scheduled-worker",
    )

    item = repository.list_items(job_id)[0]
    assert item["status"] == "pending"
    available_at = datetime.fromisoformat(str(item["available_at"]))
    assert (available_at - datetime.now(timezone.utc)).total_seconds() > 590
    assert list(repository.iter_runnable()) == []


def test_structured_no_content_is_completed_without_failure_code(app):
    service, repository, job_id = create_job(app, 1)
    service.start(job_id)
    claimed = repository.claim(job_id, "worker", 1)
    assert claimed

    repository.complete_item(
        job_id,
        str(claimed[0]["id"]),
        {
            "status": "completed",
            "outcome": "no_content",
            "outcome_code": "NO_CONTENT",
            "error_code": "NO_CONTENT",
            "output_count": 0,
        },
        worker_id="worker",
    )
    assert repository.finalize_if_done(job_id)

    item = repository.list_items(job_id)[0]
    job = repository.get(job_id)
    assert item["status"] == "completed"
    assert item["error_code"] is None
    assert repository.outcome_codes(job_id) == ["NO_CONTENT"]
    assert job["status"] == "completed"
    assert job["failed_items"] == 0


def test_budget_block_returns_item_and_pauses_new_work(app):
    class BudgetBlocked(RuntimeError):
        code = "BUDGET-001"

    service, repository, job_id = create_job(app, 1)
    service.start(job_id)
    BoundedJobWorker(repository, lambda item: (_ for _ in ()).throw(BudgetBlocked("已達上限"))).run_job(
        job_id
    )
    assert repository.get(job_id)["status"] == "budget_exceeded"
    item = repository.list_items(job_id)[0]
    assert item["status"] == "pending"
    assert item["attempts"] == 0


def test_unsent_provider_cooldown_preserves_the_whole_queue_and_attempt_budget(app):
    from inktime.app.providers.openai_compatible import ProviderHTTPError

    service, repository, job_id = create_job(app, 125)
    service.start(job_id)
    called = []

    def unavailable(item):
        called.append(item["id"])
        raise ProviderHTTPError("cooldown", "VLM-005", retry_after=300)

    before = datetime.now(timezone.utc)
    worker = BoundedJobWorker(repository, unavailable, concurrency=1)
    worker.run_job(job_id)
    assert len(called) == 1
    assert worker.failure_count == 0
    job = repository.get(job_id)
    assert job["status"] == "retrying"
    assert job["failed_items"] == job["completed_items"] == 0
    assert job["spent"] == 0
    with app.extensions["inktime_database"].session() as connection:
        rows = connection.execute(
            "SELECT status,attempts,available_at,worker_id,lease_until FROM job_items WHERE job_id=?",
            (job_id,),
        ).fetchall()
    assert len(rows) == 125
    assert all(row["status"] == "pending" and row["attempts"] == 0 for row in rows)
    assert all(datetime.fromisoformat(row["available_at"]) >= before + timedelta(seconds=299) for row in rows)
    assert all(row["worker_id"] is None and row["lease_until"] is None for row in rows)
    assert repository.claim(job_id, "too-early", 125) == []
    from inktime.app.api.jobs import _job_status_view, _job_item_view
    with app.test_request_context():
        view = _job_status_view(job)
    assert view["blocker_code"] == "PROVIDER-WAIT"
    assert view["provider_waiting_items"] == 125
    assert "未送出" in view["status_summary"]
    assert _job_item_view(repository.list_items(job_id)[0])["explanation_title"] == "等待 Provider／額度恢復"
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            "UPDATE job_items SET available_at=? WHERE job_id=?",
            ((before - timedelta(seconds=1)).isoformat(), job_id),
        )
    BoundedJobWorker(repository, lambda item: {"photo_id": item["photo_id"]}).run_job(job_id)
    assert repository.get(job_id)["status"] == "completed"
    assert repository.get(job_id)["completed_items"] == 125


@pytest.mark.parametrize("flags", [
    {"request_started": True}, {"vision_started": True}, {"ambiguous": True},
])
def test_provider_error_after_send_never_becomes_safe_queue_deferral(app, flags):
    from inktime.app.providers.openai_compatible import ProviderHTTPError

    service, repository, job_id = create_job(app, 1)
    service.start(job_id)
    error = ProviderHTTPError("not safe to resend", "VLM-005", retry_after=300, **flags)
    BoundedJobWorker(repository, lambda item: (_ for _ in ()).throw(error), max_attempts=1).run_job(job_id)
    item = repository.list_items(job_id)[0]
    assert item["status"] == "failed"
    assert item["attempts"] == 1


@pytest.mark.parametrize("identity", [None, "", "   "])
def test_item_writes_require_a_worker(app, identity):
    service, repository, job_id = create_job(app, 1)
    service.start(job_id)
    item_id = repository.claim(job_id, "owner", 1)[0]["id"]
    for method, args in (
        (repository.defer_item, (item_id,)),
        (repository.complete_item, (job_id, item_id, {})),
        (repository.record_late_completion, (job_id, item_id, {})),
        (repository.fail_item, (job_id, item_id, "TEST", "failure")),
    ):
        with pytest.raises(ValueError, match="worker_id"):
            method(*args, worker_id=identity)
        with pytest.raises(TypeError):
            method(*args)
    assert repository.complete_item(job_id, item_id, {}, worker_id="owner")


def test_provider_deferral_obeys_worker_lease_ownership(app):
    service, repository, job_id = create_job(app, 2)
    service.start(job_id)
    item = repository.claim(job_id, "owner", 1)[0]
    assert not repository.defer_item(
        item["id"], "stale-owner", retry_after_seconds=300, defer_pending=True,
    )
    assert len(repository.claim(job_id, "other-owner", 1)) == 1


@pytest.mark.parametrize("code,expected_calls", [("CONFIG_INVALID", 1), ("AUTH_REQUIRED", 1), ("VLM-004", 3)])
def test_incompatible_provider_pauses_before_consuming_the_remaining_queue(app, code, expected_calls):
    from inktime.app.providers.openai_compatible import ProviderHTTPError

    service, repository, job_id = create_job(app, 20)
    service.start(job_id)
    called = []

    def incompatible(item):
        called.append(item["id"])
        raise ProviderHTTPError("review provider", code, request_started=True)

    BoundedJobWorker(repository, incompatible, concurrency=1).run_job(job_id)
    assert len(called) == expected_calls
    assert repository.get(job_id)["status"] == "paused"
    items = repository.list_items(job_id, limit=50)
    assert sum(item["status"] == "pending" and item["attempts"] == 0 for item in items) == 20 - expected_calls


def test_success_breaks_consecutive_schema_failure_safety_pause(app):
    from inktime.app.providers.openai_compatible import ProviderHTTPError

    service, repository, job_id = create_job(app, 8)
    service.start(job_id)
    called = []

    def alternating(item):
        called.append(item["id"])
        if len(called) % 3:
            raise ProviderHTTPError("invalid schema", "VLM-004", request_started=True)
        return {"photo_id": item["photo_id"]}

    BoundedJobWorker(repository, alternating, concurrency=1).run_job(job_id)
    assert len(called) == 8
    assert repository.get(job_id)["status"] == "completed_with_errors"


@pytest.mark.parametrize("wrapped", [False, True])
def test_isolated_input_rejection_keeps_other_photos_running_after_proven_success(app, wrapped):
    from inktime.app.providers.base import ProviderCallTrace
    from inktime.app.providers.openai_compatible import ProviderHTTPError

    service, repository, job_id = create_job(app, 8)
    service.start(job_id)
    calls = []

    def process(item):
        calls.append(item["id"])
        if len(calls) == 2:
            raise ProviderHTTPError("rejected image", "CONFIG_INVALID", request_started=True,
                                    http_status=None if wrapped else 400,
                                    call_trace=ProviderCallTrace(http_status=400) if wrapped else None)
        return {"photo_id": item["photo_id"]}

    BoundedJobWorker(repository, process, concurrency=1).run_job(job_id)
    job = repository.get(job_id)
    assert len(calls) == 8
    assert job["status"] == "completed_with_errors"
    assert job["completed_items"] == 7 and job["failed_items"] == 1


def test_repeated_input_rejections_pause_even_after_success(app):
    from inktime.app.providers.openai_compatible import ProviderHTTPError

    service, repository, job_id = create_job(app, 10)
    service.start(job_id)
    calls = []

    def process(item):
        calls.append(item["id"])
        if len(calls) > 1:
            raise ProviderHTTPError("rejected image", "CONFIG_INVALID", http_status=400, request_started=True)
        return {"photo_id": item["photo_id"]}

    BoundedJobWorker(repository, process, concurrency=1).run_job(job_id)
    assert len(calls) == 4
    assert repository.get(job_id)["status"] == "paused"


def test_keyset_queue_reaches_old_job_after_more_than_one_hundred(app):
    repository = app.extensions["inktime_job_repository"]
    service = app.extensions["inktime_job_service"]
    job_ids = []
    for index in range(101):
        job_id = repository.create_maintenance(
            kind="cleanup", name=f"清理 {index}", settings={}, created_by="tester", priority=6
        )
        service.start(job_id)
        job_ids.append(job_id)
    runnable = list(repository.iter_runnable())
    assert len(runnable) == 101
    assert str(runnable[-1]["id"]) == job_ids[-1]


def test_analysis_selector_keyset_returns_1200_unique_eligible_active_photos(app):
    photo_ids = add_photos(app, 1200)
    repository = app.extensions["inktime_job_repository"]
    with app.extensions["inktime_database"].session() as connection:
        connection.execute(
            "UPDATE photos SET local_features_status='complete',"
            "local_candidate_score=CAST(substr(relative_path,1,instr(relative_path,'.')-1) AS REAL) % 101"
        )
        connection.execute("UPDATE photos SET eligible=0 WHERE id=?", (photo_ids[0],))
        connection.execute("UPDATE photos SET lifecycle_status='missing' WHERE id=?", (photo_ids[1],))
    preview = repository.selection_preview(analysis_fingerprint="plan-a", limit=None)
    selected = list(repository.iter_pending_photo_ids(analysis_fingerprint="plan-a", limit=None))
    assert preview["total_active"] == 1199
    assert preview["excluded"] == 1
    assert preview["missing"] == 1
    assert preview["pending_total"] == 1198
    assert len(selected) == 1198
    assert len(set(selected)) == 1198
    assert photo_ids[0] not in selected and photo_ids[1] not in selected
    with app.extensions["inktime_database"].session() as connection:
        expected = [
            str(row["id"])
            for row in connection.execute(
                "SELECT id FROM photos WHERE lifecycle_status='active' AND eligible=1 "
                "ORDER BY COALESCE(local_candidate_score,-1) DESC,id ASC"
            )
        ]
    assert selected == expected
    assert list(repository.iter_pending_photo_ids(analysis_fingerprint="plan-a", limit=137)) == expected[:137]


@pytest.mark.parametrize("selection_mode", ["pending", "force_all"])
def test_analysis_selector_waits_for_local_preprocessing(app, selection_mode):
    ready, pending, failed = add_photos(app, 3)
    repository = app.extensions["inktime_job_repository"]
    with app.extensions["inktime_database"].session() as connection:
        connection.execute("UPDATE photos SET local_features_status='complete' WHERE id=?", (ready,))
        connection.execute("UPDATE photos SET local_features_status='failed' WHERE id=?", (failed,))
    options = {"analysis_fingerprint": "plan-a", "selection_mode": selection_mode}
    preview = repository.selection_preview(**options)
    assert preview["total_active"] == 3
    assert preview["pending_total"] == preview["limited_to"] == 1
    assert list(repository.iter_pending_photo_ids(**options)) == [ready]
    with app.extensions["inktime_database"].session() as connection:
        connection.execute("UPDATE photos SET local_features_status='complete' WHERE id=?", (pending,))
    assert repository.selection_preview(**options)["pending_total"] == 2
    assert set(repository.iter_pending_photo_ids(**options)) == {ready, pending}


def test_active_dedupe_key_prevents_duplicate_maintenance_work(app):
    repository = app.extensions["inktime_job_repository"]
    first = repository.create_maintenance(
        kind="cleanup",
        name="快取清理",
        settings={},
        created_by="tester",
        dedupe_key="scheduled:cache_cleanup",
    )
    second = repository.create_maintenance(
        kind="cleanup",
        name="快取清理",
        settings={},
        created_by="tester",
        dedupe_key="scheduled:cache_cleanup",
    )
    assert second == first
    with app.extensions["inktime_database"].session() as connection:
        created = connection.execute(
            "SELECT message FROM job_events WHERE job_id=? AND event='created'",
            (first,),
        ).fetchall()
    assert [str(row["message"]) for row in created] == ["已建立 cleanup 維護工作"]


def test_each_maintenance_job_has_one_kind_specific_created_event(app):
    repository = app.extensions["inktime_job_repository"]
    for kind in ("scan", "backup", "webhook", "render_preview"):
        job_id = repository.create_maintenance(
            kind=kind,
            name=f"{kind} test",
            settings={},
            created_by="tester",
        )
        with app.extensions["inktime_database"].session() as connection:
            rows = connection.execute(
                "SELECT message FROM job_events WHERE job_id=? AND event='created'",
                (job_id,),
            ).fetchall()
        assert [str(row["message"]) for row in rows] == [f"已建立 {kind} 維護工作"]


def test_preview_capacity_failure_leaves_no_job_item_or_event(app):
    repository = app.extensions["inktime_job_repository"]
    owner_job_id = repository.create_maintenance_with_capacity(
        kind="render_preview",
        name="capacity owner",
        settings={},
        created_by="same-user",
        priority=6,
        per_user_limit=1,
        system_limit=8,
    )
    with app.extensions["inktime_database"].session() as connection:
        created = connection.execute(
            "SELECT message FROM job_events WHERE job_id=? AND event='created'",
            (owner_job_id,),
        ).fetchall()
        before = tuple(
            int(value)
            for value in connection.execute(
                "SELECT (SELECT COUNT(*) FROM jobs),"
                "(SELECT COUNT(*) FROM job_items),"
                "(SELECT COUNT(*) FROM job_events)"
            ).fetchone()
        )
    assert [str(row["message"]) for row in created] == ["已建立 render_preview 維護工作"]
    with pytest.raises(PreviewCapacityError):
        repository.create_maintenance_with_capacity(
            kind="render_preview",
            name="must roll back",
            settings={},
            created_by="same-user",
            priority=6,
            per_user_limit=1,
            system_limit=8,
        )
    with app.extensions["inktime_database"].session() as connection:
        after = tuple(
            int(value)
            for value in connection.execute(
                "SELECT (SELECT COUNT(*) FROM jobs),"
                "(SELECT COUNT(*) FROM job_items),"
                "(SELECT COUNT(*) FROM job_events)"
            ).fetchone()
        )
        leaked = connection.execute("SELECT COUNT(*) FROM jobs WHERE name='must roll back'").fetchone()[0]
    assert after == before
    assert int(leaked) == 0


@pytest.mark.parametrize("first_kind,second_kind", [("analysis", "analysis_batch"), ("analysis_batch", "analysis")])
def test_analysis_reservation_rechecks_explicit_ids_inside_transaction(app, first_kind, second_kind):
    from inktime.app.repositories.analysis_reservations import AnalysisReservationConflict

    photo_id = add_photos(app, 1)[0]
    repository = app.extensions["inktime_job_repository"]
    first = repository.create(
        kind=first_kind, name="first", strategy="single", settings={}, created_by=None,
        photo_ids=[photo_id], analysis_fingerprint="first-plan",
    )
    with pytest.raises(AnalysisReservationConflict):
        repository.create(
            kind=second_kind, name="second", strategy="single", settings={}, created_by=None,
            photo_ids=[photo_id], analysis_fingerprint="different-plan", force_recompute=True,
        )
    preview = repository.selection_preview(analysis_fingerprint="different-plan", selection_mode="force_all")
    assert preview["already_queued"] == 1 and preview["pending_total"] == 0
    assert list(repository.iter_pending_photo_ids(analysis_fingerprint="different-plan", selection_mode="force_all")) == []
    assert len(repository.list()) == 1
    repository.cancel(first)
    assert repository.create(
        kind=second_kind, name="after cancel", strategy="single", settings={}, created_by=None,
        photo_ids=[photo_id], analysis_fingerprint="different-plan",
    )


def test_realtime_and_batch_reserve_one_owner_when_candidates_race(app):
    import threading
    from inktime.app.repositories.analysis_reservations import AnalysisReservationConflict

    photo_id = add_photos(app, 1)[0]
    repository = app.extensions["inktime_job_repository"]
    barrier = threading.Barrier(2)

    def reserve(kind):
        barrier.wait(timeout=5)
        try:
            return repository.create(
                kind=kind, name=kind, strategy="single", settings={}, created_by=None,
                photo_ids=[photo_id], analysis_fingerprint=kind,
            )
        except AnalysisReservationConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(reserve, ["analysis", "analysis_batch"]))
    assert sum(result is not None for result in results) == 1
    assert len(repository.list()) == 1


@pytest.mark.parametrize("configured_cap, expected_cap", [(1200, 1200), (8000, 1200), (300, 300)])
def test_cost_preview_uses_same_output_ceiling_as_live_analysis(app, configured_cap, expected_cap):
    from inktime.app.api.jobs import _estimate_plan
    from inktime.app.domain.analysis.plan import analysis_output_token_cap
    app.extensions["inktime_settings_repository"] = {
        "budget.max_tokens": 8000, "budget.full_analysis_max_tokens": configured_cap,
    }
    with app.test_request_context():
        preview = _estimate_plan(3, "single", {"model": "mock", "provider_route": []})
    assert preview["estimated_output_tokens"] == 3 * expected_cap
    assert preview["estimated_output_tokens"] == 3 * analysis_output_token_cap(app.extensions["inktime_settings_repository"])
    assert preview["price_known"] is False


@pytest.mark.parametrize("batch_identity", [False, True])
def test_pending_selection_matches_saved_analysis_identity(app, batch_identity):
    from inktime.app.api.jobs import _analysis_plan
    from inktime.app.domain.analysis.plan import fingerprint, stored_analysis_fingerprint

    photo_id = add_photos(app, 1)[0]
    with app.test_request_context():
        plan, _ = _analysis_plan("local")
    identity = stored_analysis_fingerprint(plan)
    repository = app.extensions["inktime_job_repository"]
    with app.extensions["inktime_database"].session() as connection:
        connection.execute("UPDATE photos SET eligible=1,local_features_status='complete' WHERE id=?", (photo_id,))
        connection.execute(
            "INSERT INTO photo_analysis(photo_id,schema_version,stage,raw_json,analysis_fingerprint,created_at) "
            "VALUES (?,5,'single','{}',?,?)",
            (photo_id, fingerprint(plan) if batch_identity else identity, datetime.now(timezone.utc).isoformat()),
        )
    assert repository.selection_preview(analysis_fingerprint=identity, alternate_analysis_fingerprint=fingerprint(plan))["limited_to"] == 0
    changed = dict(plan, prompt_version="changed-model-prompt")
    assert repository.selection_preview(analysis_fingerprint=stored_analysis_fingerprint(changed), alternate_analysis_fingerprint=fingerprint(changed))["limited_to"] == 1

    assert list(repository.iter_pending_photo_ids(
        analysis_fingerprint=identity, alternate_analysis_fingerprint=fingerprint(plan),
    )) == []

    from inktime.app.domain.jobs.failure_policy import NoEligibleCandidatesError
    with pytest.raises(NoEligibleCandidatesError):
        app.extensions["inktime_job_service"].create_analysis_job(
            name="no duplicate work", strategy="local", settings={}, created_by="test", budget_limit=None,
            analysis_spec=plan, analysis_fingerprint=identity,
        )
