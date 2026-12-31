from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import multiprocessing
from pathlib import Path
import sqlite3
import threading
import time
from uuid import uuid4

from PIL import Image
import pytest
import requests

from inktime.app.db.connection import ManagedConnection
from inktime.app.providers.base import ProviderResponse, Usage
from inktime.app.providers.openai_compatible import OpenAICompatibleProvider
from inktime.app.providers.router import FailoverVisionProvider, ProviderChannel
from inktime.app.repositories.jobs import PreviewCapacityError
from inktime.app.services.render_cache import BoundedRenderCache
from inktime.app.services.weather import WeatherService
from inktime.app.workers.job_worker import BoundedJobWorker
from inktime.app.workers.process_boundary import KillableProcessBoundary, ProcessCallError, ProcessCallTimeout


@pytest.fixture
def boundary_log_records():
    logger = logging.getLogger("process_boundary")
    original_level = logger.level
    records: list[logging.LogRecord] = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = Capture()
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(original_level)


def _hang(_item):
    time.sleep(5)
    return {"stage": "too_late"}


def _hang_call(*, seconds: float):
    time.sleep(seconds)
    return "late"


def _return_call(*, value: str):
    return value


class _FaultyReceiver:
    def __init__(self, receiver, failure: str):
        self.receiver = receiver
        self.failure = failure

    def poll(self, *_args, **_kwargs):
        if self.failure == "poll":
            raise RuntimeError("simulated poll failure")
        return True

    def recv(self):
        if self.failure == "recv":
            raise RuntimeError("simulated recv failure")
        return self.receiver.recv()

    def close(self):
        self.receiver.close()
        raise RuntimeError("simulated close failure")


class _FaultContext:
    def __init__(self, failure: str):
        self.context = multiprocessing.get_context("spawn")
        self.failure = failure

    def Pipe(self, *, duplex=False):  # noqa: N802 - multiprocessing API
        receiver, sender = self.context.Pipe(duplex=duplex)
        return _FaultyReceiver(receiver, self.failure), sender

    def Process(self, **kwargs):  # noqa: N802 - multiprocessing API
        return self.context.Process(**kwargs)

    def get_start_method(self):
        return self.context.get_start_method()


class _StartFailureProcess:
    def start(self):
        raise RuntimeError("simulated start failure")


class _StartFailureContext:
    def __init__(self):
        self.context = multiprocessing.get_context("spawn")

    def Pipe(self, *, duplex=False):  # noqa: N802 - multiprocessing API
        return self.context.Pipe(duplex=duplex)

    def Process(self, **_kwargs):  # noqa: N802 - multiprocessing API
        return _StartFailureProcess()

    def get_start_method(self):
        return self.context.get_start_method()


class _ProviderHandler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 - stdlib callback name
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        payload = json.dumps(
            {
                "choices": [{"message": {"content": "{}"}}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1},
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, _format, *_args):
        return None


class _InvalidVisionResponseHandler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 - stdlib callback name
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        payload = b"not-json"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, _format, *_args):
        return None


class _ForbiddenParentSession:
    def post(self, *_args, **_kwargs):
        raise AssertionError("parent HTTP session must not be used by isolated child")

    def close(self):
        return None


class _CooperativeProvider(OpenAICompatibleProvider):
    def process_spec(self):
        return None

    def analyze(self, **_kwargs):
        return ProviderResponse("cooperative", Usage())


def test_hard_timeout_terminates_joins_and_rejects_late_result(app):
    repository = app.extensions["inktime_job_repository"]
    job_id = repository.create_maintenance(
        kind="cleanup", name="hard timeout", settings={}, created_by="test"
    )
    app.extensions["inktime_job_service"].start(job_id)
    worker = BoundedJobWorker(
        repository,
        _hang,
        concurrency=1,
        queue_multiplier=1,
        timeout_seconds=0.1,
        hard_timeout=True,
        max_attempts=1,
    )

    started = time.monotonic()
    worker.run_job(job_id)

    assert time.monotonic() - started < 2
    item = repository.list_items(job_id)[0]
    assert item["status"] == "failed"
    assert item["error_code"] == "JOB-004"
    assert item["result_json"] is None
    assert worker.child_observability() == {
        "active": 0,
        "active_max": 1,
        "timeouts": 1,
        "terminated": 1,
    }
    assert not [child for child in multiprocessing.active_children() if child.name == "inktime-bounded-child"]


def test_soft_timeout_reaches_shutdown_fence_without_external_stop(app, monkeypatch):
    from concurrent.futures import Future
    from types import SimpleNamespace
    import inktime.app.workers.job_worker as module

    repository = app.extensions["inktime_job_repository"]
    job_id = repository.create_maintenance(
        kind="cleanup", name="soft timeout", settings={}, created_by="test",
    )
    app.extensions["inktime_job_service"].start(job_id)
    clock = {"now": 100.0, "waits": 0}
    shutdown = []

    class PendingExecutor:
        def __init__(self, **kwargs):
            pass

        def submit(self, function, item, accepted):
            future = Future()
            future.set_running_or_notify_cancel()
            return future

        def shutdown(self, *, wait, cancel_futures):
            shutdown.append((wait, cancel_futures))

    def bounded_wait(futures, timeout=None, **kwargs):
        clock["waits"] += 1
        assert clock["waits"] < 6, "soft timeout never established a shutdown deadline"
        assert timeout is not None
        clock["now"] += max(float(timeout), 0.01)
        return set(), set(futures)

    monkeypatch.setattr(module, "ThreadPoolExecutor", PendingExecutor)
    monkeypatch.setattr(module, "wait", bounded_wait)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    worker = BoundedJobWorker(repository, lambda item: {}, concurrency=1, timeout_seconds=1)
    worker.SHUTDOWN_DRAIN_SECONDS = 0.1
    worker.run_job(job_id)
    item = repository.list_items(job_id)[0]
    assert item["status"] == "failed"
    assert item["error_code"] == "JOB-SHUTDOWN-AMBIGUOUS"
    assert item["attempts"] == 1
    assert shutdown == [(False, True)]


def test_shutdown_fences_running_future_and_only_retries_queued_work(app):
    repository = app.extensions["inktime_job_repository"]
    job_id = repository.create_maintenance(
        kind="cleanup", name="shutdown fence", settings={}, created_by="test"
    )
    app.extensions["inktime_job_service"].start(job_id)
    database = app.extensions["inktime_database"]
    second_item_id = str(uuid4())
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO job_items(id,job_id,photo_id,available_at) VALUES (?,?,NULL,?)",
            (second_item_id, job_id, datetime.now(timezone.utc).isoformat()),
        )
    item_ids = {str(item["id"]) for item in repository.list_items(job_id)}

    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    calls: dict[str, int] = {}
    worker_holder = {}
    running_item_id: dict[str, str] = {}

    def processor(item):
        item_id = str(item["id"])
        calls[item_id] = calls.get(item_id, 0) + 1
        if "id" not in running_item_id:
            # Claim re-fetches rows by ID without preserving SELECT order; the
            # processor is the authoritative observation of the running Future.
            running_item_id["id"] = item_id
            started.set()
            worker_holder["worker"].request_stop(deadline=time.monotonic() + 0.01)
            release.wait(timeout=2)
        finished.set()
        return {"stage": "shutdown-fence", "_actual_cost": 0}

    worker = BoundedJobWorker(
        repository,
        processor,
        concurrency=1,
        queue_multiplier=2,
        timeout_seconds=0.05,
        max_attempts=2,
    )
    worker_holder["worker"] = worker
    runner = threading.Thread(target=worker.run_job, args=(job_id,))
    runner.start()
    assert started.wait(timeout=1)
    runner.join(timeout=2)
    assert not runner.is_alive()
    release.set()
    assert finished.wait(timeout=1)

    actual_running_item_id = running_item_id["id"]
    queued_item_id = next(item_id for item_id in item_ids if item_id != actual_running_item_id)
    items = {str(item["id"]): item for item in repository.list_items(job_id)}
    assert items[actual_running_item_id]["status"] == "failed"
    assert items[actual_running_item_id]["error_code"] == "JOB-SHUTDOWN-AMBIGUOUS"
    assert items[actual_running_item_id]["attempts"] == 1
    assert items[queued_item_id]["status"] == "pending"
    # Thread dispatch stops at concurrency: this item was never submitted,
    # so shutdown must leave it unclaimed rather than invent a failed attempt.
    assert items[queued_item_id]["error_code"] is None
    assert items[queued_item_id]["attempts"] == 0
    assert items[queued_item_id]["worker_id"] is None
    assert calls == {actual_running_item_id: 1}

    with database.transaction() as connection:
        connection.execute(
            "UPDATE job_items SET available_at=? WHERE id=?",
            (datetime.now(timezone.utc).isoformat(), queued_item_id),
        )
    retry_worker = BoundedJobWorker(
        repository,
        processor,
        concurrency=1,
        queue_multiplier=1,
        max_attempts=2,
    )
    worker_holder["worker"] = retry_worker
    retry_worker.run_job(job_id)
    assert calls == {actual_running_item_id: 1, queued_item_id: 1}


def test_provider_call_process_boundary_has_hard_cap_and_shutdown_cleanup():
    boundary = KillableProcessBoundary(max_processes=1, terminate_grace_seconds=0.1)
    try:
        boundary.call(_hang_call, timeout_seconds=0.1, kwargs={"seconds": 5})
    except ProcessCallTimeout:
        pass
    else:
        raise AssertionError("provider child should time out")
    assert boundary.observability() == {
        "active": 0,
        "active_max": 1,
        "timeout": 1,
        "terminated": 1,
        "cooperative": 0,
    }
    boundary.shutdown()
    assert not [
        child for child in multiprocessing.active_children() if child.name == "inktime-provider-child"
    ]


def test_provider_capacity_timeout_logs_prestart_retryable_truth(boundary_log_records):
    boundary = KillableProcessBoundary(max_processes=1, terminate_grace_seconds=0.1)
    assert boundary._slots.acquire(timeout=0.1)
    try:
        with pytest.raises(ProcessCallTimeout) as raised:
            boundary.call_provider(
                {"provider_kind": "openai_compatible"},
                "analyze",
                timeout_seconds=0.05,
                kwargs={},
            )
    finally:
        boundary._slots.release()

    assert raised.value.child_started is False
    assert raised.value.request_started is not True
    assert raised.value.ambiguous is not True
    failure = next(
        record
        for record in reversed(boundary_log_records)
        if getattr(record, "event", "") == "boundary_call_timeout"
    )
    assert failure.retryable is True
    assert failure.ambiguous is False
    assert failure.details["child_started"] is False
    assert failure.details["request_started"] is False


def test_started_provider_timeout_logs_final_ambiguous_truth(monkeypatch, boundary_log_records):
    boundary = KillableProcessBoundary(max_processes=1)

    def raise_unknown_outcome(*_args, **_kwargs):
        error = ProcessCallTimeout("provider child process timeout")
        error.child_started = True
        raise error

    monkeypatch.setattr(boundary, "_run", raise_unknown_outcome)
    with pytest.raises(ProcessCallTimeout) as raised:
        boundary.call_provider(
            {"provider_kind": "openai_compatible"},
            "analyze",
            timeout_seconds=0.1,
            kwargs={},
        )

    assert raised.value.child_started is True
    assert raised.value.request_started is True
    assert raised.value.vision_started is True
    assert raised.value.ambiguous is True
    failure = next(
        record
        for record in reversed(boundary_log_records)
        if getattr(record, "event", "") == "boundary_call_timeout"
    )
    assert failure.retryable is False
    assert failure.ambiguous is True
    assert failure.details["child_started"] is True
    assert failure.details["request_started"] is True
    assert failure.details["vision_started"] is True


def test_authoritative_child_false_metadata_is_preserved(monkeypatch, boundary_log_records):
    boundary = KillableProcessBoundary(max_processes=1)

    def raise_authoritative_failure(*_args, **_kwargs):
        error = ProcessCallError("provider rejected request before transport")
        error.child_started = True
        error.request_started = False
        error.vision_started = False
        error.ambiguous = False
        raise error

    monkeypatch.setattr(boundary, "_run", raise_authoritative_failure)
    with pytest.raises(ProcessCallError) as raised:
        boundary.call_provider(
            {"provider_kind": "openai_compatible"},
            "analyze",
            timeout_seconds=0.1,
            kwargs={},
        )

    assert raised.value.child_started is True
    assert raised.value.request_started is False
    assert raised.value.vision_started is False
    assert raised.value.ambiguous is False
    failure = next(
        record
        for record in reversed(boundary_log_records)
        if getattr(record, "event", "") == "boundary_call_error"
    )
    assert failure.ambiguous is False
    assert failure.details["request_started"] is False
    assert failure.details["vision_started"] is False


def test_parent_cancel_callback_exception_still_reaps_child_and_releases_slot():
    boundary = KillableProcessBoundary(max_processes=1, terminate_grace_seconds=0.1)

    def broken_cancel():
        raise RuntimeError("simulated cancel callback failure")

    with pytest.raises(RuntimeError, match="cancel callback"):
        boundary.call(
            _hang_call,
            timeout_seconds=5,
            kwargs={"seconds": 5},
            cancel_requested=broken_cancel,
            process_name="inktime-cancel-fault-child",
        )
    assert boundary.observability()["active"] == 0
    assert boundary.call(_return_call, timeout_seconds=5, kwargs={"value": "reused"}) == "reused"
    boundary.shutdown()
    boundary.shutdown()
    assert not [
        child for child in multiprocessing.active_children() if child.name == "inktime-cancel-fault-child"
    ]


def test_child_start_failure_keeps_metrics_zero_and_releases_slot():
    boundary = KillableProcessBoundary(max_processes=1, terminate_grace_seconds=0.1)
    boundary._context = _StartFailureContext()
    with pytest.raises(RuntimeError, match="start failure"):
        boundary.call(
            _return_call,
            timeout_seconds=1,
            kwargs={"value": "never-started"},
        )
    assert boundary.observability() == {
        "active": 0,
        "active_max": 0,
        "timeout": 0,
        "terminated": 0,
        "cooperative": 0,
    }
    boundary._context = multiprocessing.get_context("spawn")
    assert boundary.call(_return_call, timeout_seconds=1, kwargs={"value": "reused"}) == "reused"


@pytest.mark.parametrize("failure", ["poll", "recv"])
def test_parent_pipe_exception_still_reaps_child(failure):
    boundary = KillableProcessBoundary(max_processes=1, terminate_grace_seconds=0.1)
    boundary._context = _FaultContext(failure)
    with pytest.raises(RuntimeError, match=failure):
        boundary.call(
            _hang_call,
            timeout_seconds=5,
            kwargs={"seconds": 5},
            process_name=f"inktime-{failure}-fault-child",
        )
    assert boundary.observability()["active"] == 0
    boundary._context = multiprocessing.get_context("spawn")
    assert boundary.call(_return_call, timeout_seconds=5, kwargs={"value": "reused"}) == "reused"
    boundary.shutdown()
    assert not [
        child for child in multiprocessing.active_children() if child.name == f"inktime-{failure}-fault-child"
    ]


def test_four_parent_threads_use_spawned_provider_children_without_inheriting_session(
    tmp_path: Path,
):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ProviderHandler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    image = tmp_path / "provider.jpg"
    Image.new("RGB", (8, 8), "white").save(image)
    provider = OpenAICompatibleProvider(
        name="spawn-test",
        base_url=f"http://127.0.0.1:{server.server_port}",
        api_key="",
        options={"allow_private_http": True},
        timeout=5,
        session=_ForbiddenParentSession(),
    )
    router = FailoverVisionProvider([ProviderChannel(provider=provider, max_concurrency=4)])
    boundary = KillableProcessBoundary(max_processes=2)
    try:
        with ThreadPoolExecutor(max_workers=4) as executor:
            responses = list(
                executor.map(
                    lambda _index: router.analyze_isolated(
                        boundary,
                        image_path=image,
                        model="test-model",
                        detail="low",
                        stage="stage_one",
                    ),
                    range(4),
                )
            )
        assert [response.content for response in responses] == ["{}"] * 4
        assert boundary.start_method == "spawn"
        assert boundary.observability()["active_max"] <= 2
    finally:
        boundary.shutdown()
        server.shutdown()
        server.server_close()
    assert not [
        child for child in multiprocessing.active_children() if child.name == "inktime-provider-child"
    ]


def test_isolated_vision_failure_preserves_no_failover_metadata(tmp_path: Path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _InvalidVisionResponseHandler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    image = tmp_path / "provider-invalid.jpg"
    Image.new("RGB", (8, 8), "white").save(image)
    provider = OpenAICompatibleProvider(
        name="isolated-invalid",
        base_url=f"http://127.0.0.1:{server.server_port}",
        api_key="",
        options={"allow_private_http": True},
        timeout=5,
        session=_ForbiddenParentSession(),
    )
    router = FailoverVisionProvider([ProviderChannel(provider=provider)])
    boundary = KillableProcessBoundary(max_processes=1)
    try:
        with pytest.raises(ProcessCallError) as raised:
            router.analyze_isolated(
                boundary,
                image_path=image,
                model="test-model",
                detail="low",
                stage="stage_one",
            )
        assert raised.value.vision_started is True
        assert raised.value.request_started is True
        assert raised.value.ambiguous is True
    finally:
        boundary.shutdown()
        server.shutdown()
        server.server_close()


def test_provider_without_serializable_spec_uses_cooperative_timeout():
    provider = _CooperativeProvider(
        name="cooperative",
        base_url="https://unused.invalid",
        api_key="",
    )
    router = FailoverVisionProvider([ProviderChannel(provider=provider)])
    boundary = KillableProcessBoundary(max_processes=1)
    response = router.analyze_isolated(
        boundary,
        image_path=Path("unused.jpg"),
        model="test",
        detail="low",
        stage="stage_one",
    )
    assert response.content == "cooperative"
    assert boundary.observability()["active_max"] == 0
    assert boundary.observability()["cooperative"] == 1


def test_preview_capacity_is_atomic_for_twenty_requests_from_one_user(app):
    repository = app.extensions["inktime_job_repository"]

    def create(index: int) -> str:
        try:
            return repository.create_maintenance_with_capacity(
                kind="render_preview",
                name=f"preview-{index}",
                settings={},
                created_by="same-user",
                priority=6,
                per_user_limit=2,
                system_limit=8,
            )
        except PreviewCapacityError as exc:
            return exc.scope

    with ThreadPoolExecutor(max_workers=20) as executor:
        results = list(executor.map(create, range(20)))
    assert results.count("user") == 18
    assert repository.active_count("render_preview", created_by="same-user") == 2
    assert repository.active_count("render_preview") == 2


def test_preview_capacity_is_atomic_for_twenty_distinct_users(app):
    repository = app.extensions["inktime_job_repository"]

    def create(index: int) -> str:
        try:
            return repository.create_maintenance_with_capacity(
                kind="render_preview",
                name=f"preview-{index}",
                settings={},
                created_by=f"user-{index}",
                priority=6,
                per_user_limit=2,
                system_limit=8,
            )
        except PreviewCapacityError as exc:
            return exc.scope

    with ThreadPoolExecutor(max_workers=20) as executor:
        results = list(executor.map(create, range(20)))
    assert results.count("system") == 12
    assert repository.active_count("render_preview") == 8


class _WeatherResponse:
    def raise_for_status(self):
        return None

    def json(self):
        return {
            "current": {
                "time": "2026-07-26T12:00",
                "temperature_2m": 30,
                "relative_humidity_2m": 70,
                "apparent_temperature": 34,
                "weather_code": 1,
            },
            "daily": {
                "temperature_2m_min": [26],
                "temperature_2m_max": [33],
                "weather_code": [1],
            },
        }


class _SlowWeatherSession:
    def __init__(self):
        self.calls = 0

    def get(self, *_args, **_kwargs):
        self.calls += 1
        time.sleep(0.05)
        return _WeatherResponse()


def test_weather_singleflight_serves_twenty_threads_with_one_refresh(app):
    settings = app.extensions["inktime_settings_repository"]
    settings.update("render.weather_enabled", True, changed_by="test", source_ip="local")
    session = _SlowWeatherSession()
    service = WeatherService(settings, session=session, wait_seconds=1)

    with ThreadPoolExecutor(max_workers=20) as executor:
        results = list(executor.map(lambda _index: service.current(), range(20)))

    assert session.calls == 1
    assert all(result and result["temperature_c"] == 30 for result in results)
    assert service.observability()["refresh"] == 1


class _WeatherSequence:
    def __init__(self):
        self.calls = 0

    def get(self, *_args, **_kwargs):
        self.calls += 1
        if self.calls == 2:
            raise requests.Timeout("private details must not replace stale")
        return _WeatherResponse()


class _FailingWeatherSession:
    def __init__(self):
        self.calls = 0

    def get(self, *_args, **_kwargs):
        self.calls += 1
        raise requests.Timeout("unavailable")


def test_weather_failure_keeps_last_success_and_honors_failure_ttl_and_key(app):
    settings = app.extensions["inktime_settings_repository"]
    settings.update("render.weather_enabled", True, changed_by="test", source_ip="local")
    session = _WeatherSequence()
    service = WeatherService(
        settings,
        session=session,
        fresh_ttl=timedelta(0),
        stale_ttl=timedelta(hours=1),
        failure_retry_ttl=timedelta(hours=1),
    )
    first = service.current()
    stale = service.current()
    retry_suppressed = service.current()
    assert stale == first == retry_suppressed
    assert session.calls == 2

    settings.update("render.weather_latitude", 24.15, changed_by="test", source_ip="local")
    separated = service.current()
    assert separated and separated["available"] is True
    assert session.calls == 3


def test_weather_cold_failure_retry_ttl_suppresses_repeated_calls(app):
    settings = app.extensions["inktime_settings_repository"]
    settings.update("render.weather_enabled", True, changed_by="test", source_ip="local")
    session = _FailingWeatherSession()
    service = WeatherService(settings, session=session, failure_retry_ttl=timedelta(hours=1))
    assert service.current()["available"] is False
    assert service.current()["available"] is False
    assert session.calls == 1


def test_sql_detection_covers_comments_cte_scripts_and_write_pragma():
    requires = ManagedConnection._requires_writer
    assert not requires("BEGIN")
    assert not requires("BEGIN DEFERRED; SELECT 1; COMMIT")
    assert requires("BEGIN IMMEDIATE")
    assert requires("BEGIN; UPDATE example SET value=1; COMMIT")
    assert requires("-- comment\n INSERT INTO example VALUES (1)")
    assert requires("/* comment */ WITH x AS (SELECT 1) UPDATE example SET value=1")
    assert requires("WITH x AS (SELECT 1) DELETE FROM example")
    assert requires("PRAGMA journal_mode=WAL")
    assert requires("SELECT 1; /* next */ CREATE TABLE example(id INTEGER)")
    assert not requires("/* comment */ WITH x AS (SELECT 1) SELECT * FROM x")
    assert not requires("WITH x AS (SELECT 'update') SELECT * FROM x")
    assert not requires("PRAGMA integrity_check")
    assert not requires("PRAGMA table_info(example)")


def test_writer_backoff_uses_bounded_jitter(monkeypatch, tmp_path: Path):
    connection = sqlite3.connect(":memory:", factory=ManagedConnection)
    metrics = {
        "writer_lock_acquisitions": 0,
        "writer_lock_wait_count": 0,
        "writer_lock_wait_ms": 0.0,
        "writer_lock_wait_max_ms": 0.0,
        "writer_lock_backoff_ms": 0.0,
        "writer_lock_wait_le_10ms": 0,
        "writer_lock_wait_le_50ms": 0,
        "writer_lock_wait_le_250ms": 0,
        "busy_timeout_count": 0,
    }
    import threading
    from inktime.app.db import connection as connection_module

    connection.configure_writer_lock(tmp_path / "writer.lock", 1, metrics, threading.Lock())
    original = connection_module.fcntl.flock
    calls = 0
    sleeps = []

    def flaky(*args):
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise BlockingIOError()
        return original(*args)

    monkeypatch.setattr(connection_module.fcntl, "flock", flaky)
    monkeypatch.setattr(connection_module.time, "sleep", sleeps.append)
    monkeypatch.setattr(connection_module.random, "uniform", lambda low, high: high)
    connection.execute("CREATE TABLE example(id INTEGER)")
    connection.close()

    assert sleeps == [0.005, 0.01]
    assert metrics["writer_lock_wait_count"] == 2
    assert metrics["writer_lock_wait_le_10ms"] == 2


def test_renderer_cache_fingerprint_is_bounded_atomic_and_corruption_safe(tmp_path: Path):
    cache = BoundedRenderCache(
        tmp_path / "cache", max_entries=2, max_bytes=2 * 1024 * 1024, retention=timedelta(days=1)
    )
    spec = {"render_settings": {"output_dimensions": [480, 800]}}
    cache.put(spec, Image.new("RGB", (20, 20), "white"))
    assert cache.get_bytes(spec) is None
    base = {
        "photo_sha": "a",
        "effective_orientation": 0,
        "orientation_source": "none",
        "manual_orientation_updated_at": None,
        "crop": [0.5, 0.5],
        "fit": "contain",
        "layout": "photo_info",
        "secondary_photo_sha": None,
        "profile": "safe_4c",
        "panel_profile": "safe_4c",
        "palette": "safe_4c",
        "dither": "nearest",
        "strength": 1.0,
        "preset": "photo_info",
        "renderer_version": "v1",
        "font_version": "font",
        "output_dimensions": [480, 800],
    }
    cache.put(base, Image.new("RGB", (20, 20), "white"))
    assert cache.get(base) is not None
    changed = dict(base, crop=[0.2, 0.5])
    assert cache.get(changed) is None
    path = cache.root / f"{cache.fingerprint(base)}.png"
    Image.new("RGB", (1, 1), "red").save(path)
    assert cache.get_bytes(base) is None
    path.write_bytes(b"broken")
    assert cache.get(base) is None
    assert not path.exists()
