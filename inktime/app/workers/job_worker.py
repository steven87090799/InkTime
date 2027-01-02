from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
import logging
import math
import multiprocessing
import threading
import time
from typing import Any, Callable
from uuid import uuid4

from inktime.app.core.logging import log_event
from inktime.app.domain.jobs.failure_policy import (
    FailureClass,
    JobShutdownAmbiguousError,
    classify_failure,
    failure_code,
)
from inktime.app.repositories.jobs import JobRepository
from inktime.app.providers.base import request_definitely_not_sent


LOGGER = logging.getLogger("job_worker")


Processor = Callable[[dict], dict]
ProgressCallback = Callable[[int], None]
ErrorCallback = Callable[[str, str, Exception, int], None]
ResultCallback = Callable[[dict], None]
FinalizeCallback = Callable[[Any, str, str], None]


class JobHardTimeoutError(TimeoutError):
    code = "JOB-004"


class JobChildError(RuntimeError):
    code = "JOB-003"


def _process_item(processor: Processor, item: dict, sender) -> None:
    """Child entrypoint: compute only and return data to the parent over a pipe."""

    try:
        # A child spawned just before Process.start() fails must not execute.
        if not sender.poll(30) or sender.recv_bytes(1) != b"1":
            return
        result = processor(item)
        cost = float(result.pop("_actual_cost", 0) or 0)
        sender.send(("ok", str(item["id"]), result, cost))
    except BaseException as exc:  # child must always report a bounded diagnostic
        sender.send(("error", type(exc).__name__))
    finally:
        sender.close()


@dataclass
class _ChildTask:
    item_id: str
    process: Any
    receiver: Any
    started_at: float


class BoundedJobWorker:
    """只維持固定數量 Future；照片總數不會放大 Worker 記憶體。"""

    MAX_CHILD_PROCESSES = 4
    LEASE_RENEWAL_INTERVAL_SECONDS = 30.0
    SHUTDOWN_DRAIN_SECONDS = 20.0

    def __init__(
        self,
        repository: JobRepository,
        processor: Processor,
        *,
        concurrency: int = 2,
        queue_multiplier: int = 2,
        max_attempts: int = 3,
        retry_interval_seconds: int | None = None,
        progress_interval_items: int = 50,
        progress_interval_seconds: int = 300,
        progress_callback: ProgressCallback | None = None,
        error_callback: ErrorCallback | None = None,
        result_callback: ResultCallback | None = None,
        finalize_callback: FinalizeCallback | None = None,
        timeout_seconds: float = 0,
        hard_timeout: bool = False,
        terminate_grace_seconds: float = 0.5,
    ) -> None:
        requested_hard_timeout = bool(hard_timeout and float(timeout_seconds) > 0)
        self.repository = repository
        self.processor = processor
        self.concurrency = max(1, concurrency)
        if requested_hard_timeout:
            self.concurrency = min(self.concurrency, self.MAX_CHILD_PROCESSES)
        self.queue_size = self.concurrency * max(1, queue_multiplier)
        self.max_attempts = max(1, int(max_attempts))
        self.retry_interval_seconds = (
            max(1, int(retry_interval_seconds)) if retry_interval_seconds is not None else None
        )
        self.progress_interval_items = max(1, progress_interval_items)
        self.progress_interval_seconds = max(1, progress_interval_seconds)
        self.progress_callback = progress_callback
        self.error_callback = error_callback
        self.result_callback = result_callback
        self.finalize_callback = finalize_callback
        self.timeout_seconds = max(0.0, float(timeout_seconds))
        self.hard_timeout = requested_hard_timeout
        self.terminate_grace_seconds = max(0.05, float(terminate_grace_seconds))
        self.worker_id = str(uuid4())
        self.stop_event = threading.Event()
        self.shutdown_deadline: float | None = None
        self.max_observed_futures = 0
        self.processed_items = 0
        self.max_items_per_run: int | None = None
        self.failure_count = 0
        self._schema_failure_streak = 0
        self._provider_rejection_streak = 0
        self.child_active = 0
        self.child_timeouts = 0
        self.child_terminated = 0
        self.child_active_max = 0
        self._last_progress_at = time.monotonic()

    def request_stop(self, *, deadline: float | None = None) -> None:
        self.stop_event.set()
        if self.shutdown_deadline is None:
            self.shutdown_deadline = deadline or (time.monotonic() + self.SHUTDOWN_DRAIN_SECONDS)
        log_event(
            LOGGER,
            logging.INFO,
            "Worker shutdown requested",
            event="worker_shutdown_requested",
            worker_id=self.worker_id,
            details={"drain_seconds": self.SHUTDOWN_DRAIN_SECONDS},
        )

    def _process(self, item) -> tuple[str, dict, float]:
        result = self.processor(dict(item))
        cost = float(result.pop("_actual_cost", 0) or 0)
        return str(item["id"]), result, cost

    def _finalize_if_done(self, job_id: str) -> bool:
        return self.repository.finalize_if_done(job_id, finalizer=self.finalize_callback)

    def _record_failure(self, job_id: str, item_id: str, exc: Exception) -> None:
        code = failure_code(exc)
        if code == "API_CREDIT_EXHAUSTED":
            if self.repository.defer_item(item_id, self.worker_id, error_code=code):
                self.repository.request_pause(job_id)
                self.repository.add_event(
                    job_id, "provider_credit_pause",
                    "OpenAI 額度或支出上限已用盡，工作已暫停。可至 OpenAI Billing 核對額度與補發日期。",
                    {"item_id": item_id, "error_code": code},
                )
            return
        if code in {"VLM-001", "VLM-002", "VLM-005", "AI-PROVIDER-TIMEOUT", "AI-PROVIDER-UNAVAILABLE"} and request_definitely_not_sent(exc):
            try:
                delay = float(getattr(exc, "retry_after", None) or 60)
            except (TypeError, ValueError):
                delay = 60.0
            delay = min(86400.0, max(1.0, delay)) if math.isfinite(delay) else 60.0
            if self.repository.defer_item(
                item_id, self.worker_id, retry_after_seconds=delay, defer_pending=True, error_code=code,
            ):
                self.repository.transition(job_id, {"running"}, "retrying", "provider_wait")
                self.repository.add_event(
                    job_id, "provider_wait", "Provider 暫時不可用，保留照片排隊；未消耗分析重試次數",
                    {"item_id": item_id, "retry_after_seconds": delay},
                )
            return
        self.failure_count += 1
        self._schema_failure_streak = self._schema_failure_streak + 1 if code == "VLM-004" else 0
        http_status = getattr(exc, "http_status", None) or getattr(getattr(exc, "call_trace", None), "http_status", None)
        rejected_input = code == "CONFIG_INVALID" and http_status == 400
        self._provider_rejection_streak = self._provider_rejection_streak + 1 if rejected_input else 0
        if code.startswith("BUDGET-"):
            if not self.repository.defer_item(item_id, self.worker_id):
                return
            self.repository.transition(
                job_id,
                {"running", "retrying"},
                "budget_exceeded",
                "budget_exceeded",
            )
            if self.error_callback:
                self.error_callback(job_id, item_id, exc, self.failure_count)
            return
        # Deterministic business/configuration outcomes are dead-lettered on
        # their first claim. Transient failures retain the bounded retry budget
        # and use a scheduled interval when one was persisted with the Job;
        # older/manual Jobs keep exponential backoff.
        attempts = 1 if classify_failure(exc) == FailureClass.TERMINAL_NO_RETRY else self.max_attempts
        recorded = self.repository.fail_item(
            job_id,
            item_id,
            code,
            str(exc),
            max_attempts=attempts,
            retry_interval_seconds=self.retry_interval_seconds,
            worker_id=self.worker_id,
        )
        if not recorded:
            return
        job = self.repository.get(job_id)
        # A single HTTP 400 after validated results may be specific to that
        # image. Keep it failed for explicit retry while draining other photos;
        # first-request failures and repeated rejections still stop the job.
        isolated_input_rejection = (
            rejected_input and job is not None and int(job["completed_items"] or 0) > 0
            and self._provider_rejection_streak < 3
        )
        if (code in {"CONFIG_INVALID", "AUTH_REQUIRED", "VLM-008"} and not isolated_input_rejection) or self._schema_failure_streak >= 3:
            self.repository.request_pause(job_id)
            self.repository.add_event(
                job_id, "provider_safety_pause",
                "模型設定／認證不相容或連續格式錯誤，先暫停工作；其餘照片保留排隊，請檢查 AI Trace 與模型設定",
                {"item_id": item_id, "error_code": code},
            )
        if self.error_callback and (
            self.failure_count <= 3 or self.failure_count % self.progress_interval_items == 0
        ):
            self.error_callback(job_id, item_id, exc, self.failure_count)

    def _record_processed(self) -> None:
        self.processed_items += 1
        now = time.monotonic()
        should_report = self.processed_items % self.progress_interval_items == 0
        should_report = should_report or now - self._last_progress_at >= self.progress_interval_seconds
        if should_report and self.progress_callback:
            self.progress_callback(self.processed_items)
            self._last_progress_at = now

    def child_observability(self) -> dict[str, int]:
        return {
            "active": self.child_active,
            "active_max": self.child_active_max,
            "timeouts": self.child_timeouts,
            "terminated": self.child_terminated,
        }

    def _stop_child(self, task: _ChildTask) -> None:
        process = task.process
        if process.is_alive():
            process.terminate()
            self.child_terminated += 1
        process.join(self.terminate_grace_seconds)
        if process.is_alive():
            process.kill()
            process.join(self.terminate_grace_seconds)
        else:
            # A second join reaps the process deterministically on all platforms.
            process.join(0)
        task.receiver.close()
        self.child_active = max(0, self.child_active - 1)

    def _defer_unstarted(self, rows) -> None:
        for row in rows:
            self.repository.defer_item(
                str(row["id"]), self.worker_id, retry_after_seconds=30, error_code="JOB-003",
            )

    def _run_process_job(self, job_id: str) -> None:
        """Run explicitly safe/picklable computation behind killable processes.

        The child never receives the repository. Only the parent claims, renews,
        retries and persists the returned result. Callers must opt in only for an
        external call or pure computation that has no database side effects.
        """

        try:
            context = multiprocessing.get_context("spawn")
        except ValueError:
            self.hard_timeout = False
            self.run_job(job_id)
            return

        tasks: dict[str, _ChildTask] = {}
        last_lease_renewal = time.monotonic()
        try:
            while not self.stop_event.is_set() or tasks:
                if self.shutdown_deadline is not None and time.monotonic() >= self.shutdown_deadline:
                    break
                job = self.repository.get(job_id)
                if job is None or job["status"] not in {"running", "retrying", "pausing"}:
                    break
                if not self.stop_event.is_set() and job["status"] in {"running", "retrying"}:
                    claimed = self.repository.claim(job_id, self.worker_id, self.concurrency - len(tasks))
                    for position, row in enumerate(claimed):
                        item = dict(row)
                        receiver = sender = None
                        try:
                            receiver, sender = context.Pipe(duplex=True)
                            process = context.Process(
                                target=_process_item,
                                args=(self.processor, item, sender),
                                name="inktime-bounded-child",
                            )
                            process.start()
                        except Exception:
                            if receiver is not None:
                                receiver.close()
                            self._defer_unstarted(claimed[position:])
                            LOGGER.exception("背景程序未啟動，未送出項目已歸還")
                            break
                        finally:
                            if sender is not None:
                                sender.close()
                        item_id = str(item["id"])
                        tasks[item_id] = _ChildTask(item_id, process, receiver, time.monotonic())
                        self.child_active += 1
                        try:
                            receiver.send_bytes(b"1")
                        except OSError:
                            # Delivery may be ambiguous. Leave this child under
                            # normal supervision and release only untouched work.
                            self._defer_unstarted(claimed[position + 1:])
                            break
                        self.child_active_max = max(self.child_active_max, self.child_active)
                    self.max_observed_futures = max(self.max_observed_futures, len(tasks))

                progressed = False
                now = time.monotonic()
                for item_id, task in list(tasks.items()):
                    if task.receiver.poll():
                        try:
                            message = task.receiver.recv()
                        except EOFError:
                            message = ("error", "ChildExited")
                        task.process.join(self.terminate_grace_seconds)
                        if task.process.is_alive():
                            self._stop_child(task)
                        else:
                            task.process.join(0)
                            task.receiver.close()
                            self.child_active = max(0, self.child_active - 1)
                        tasks.pop(item_id, None)
                        if message[0] == "ok":
                            self._schema_failure_streak = 0
                            self._provider_rejection_streak = 0
                            _state, completed_id, result, cost = message
                            if self.result_callback:
                                self.result_callback(result)
                            self.repository.complete_item(
                                job_id, str(completed_id), dict(result), float(cost), worker_id=self.worker_id
                            )
                        else:
                            self._record_failure(job_id, item_id, JobChildError(str(message[1])))
                        self._record_processed()
                        progressed = True
                        continue
                    if now - task.started_at >= self.timeout_seconds:
                        self.child_timeouts += 1
                        self._stop_child(task)
                        tasks.pop(item_id, None)
                        self._record_failure(job_id, item_id, JobHardTimeoutError("child process timeout"))
                        self._record_processed()
                        progressed = True

                if now - last_lease_renewal >= min(
                    self.LEASE_RENEWAL_INTERVAL_SECONDS,
                    max(1.0, self.timeout_seconds / 2) if self.timeout_seconds else self.LEASE_RENEWAL_INTERVAL_SECONDS,
                ):
                    self.repository.renew_leases(job_id, self.worker_id)
                    last_lease_renewal = now
                if not tasks:
                    if self._finalize_if_done(job_id):
                        break
                    if not progressed:
                        # Retry backoff is persisted; return control to Scheduler.
                        break
                if time.monotonic() - last_lease_renewal >= self.LEASE_RENEWAL_INTERVAL_SECONDS:
                    self.repository.renew_leases(job_id, self.worker_id)
                    last_lease_renewal = time.monotonic()
                if not progressed:
                    wait_seconds = 0.02
                    if self.shutdown_deadline is not None:
                        wait_seconds = min(wait_seconds, max(0.0, self.shutdown_deadline - time.monotonic()))
                    self.stop_event.wait(wait_seconds)
        finally:
            # Shutdown and every exceptional path terminate, join and reap all
            # children. Their late pipe results are deliberately never consumed.
            for item_id, task in list(tasks.items()):
                self._stop_child(task)
                self._record_failure(job_id, item_id, JobChildError("worker shutdown"))
            job = self.repository.get(job_id)
            if job is not None and job["status"] == "pausing":
                self.repository.acknowledge_pause(job_id)
            self._finalize_if_done(job_id)

    def run_job(self, job_id: str) -> None:
        self._schema_failure_streak = 0
        self._provider_rejection_streak = 0
        if self.hard_timeout:
            self._run_process_job(job_id)
            return
        futures: dict[Future, tuple[str, float]] = {}
        # Do not pre-submit work behind active threads: a provider/budget stop
        # must reach the queue before another photo starts a model request.
        dispatch_capacity = min(self.queue_size, self.concurrency)
        timed_out: set[Future] = set()
        finished_at: dict[str, float] = {}
        finished_lock = threading.Lock()
        claimed_count = 0
        timeout_triggered = False
        last_lease_renewal = time.monotonic()
        executor = ThreadPoolExecutor(max_workers=self.concurrency, thread_name_prefix="inktime")
        forced_shutdown = False

        def process_timed(item, accepted):
            # submit() can queue work before failing to start a new thread.
            if not accepted.result():
                return None
            try:
                return self._process(item)
            finally:
                with finished_lock:
                    finished_at[str(item["id"])] = time.monotonic()

        def consume(future: Future, item_id: str) -> None:
            with finished_lock:
                finished_at.pop(item_id, None)
            try:
                completed_id, result, cost = future.result()
            except Exception as exc:
                if future in timed_out and not request_definitely_not_sent(exc):
                    timeout_error = JobShutdownAmbiguousError("工作已逾時，晚到錯誤需先核對，禁止自動重送")
                    timeout_error.__cause__ = exc
                    self._record_failure(job_id, item_id, timeout_error)
                else:
                    self._record_failure(job_id, item_id, exc)
            else:
                self._schema_failure_streak = 0
                self._provider_rejection_streak = 0
                if future in timed_out:
                    self.repository.record_late_completion(
                        job_id, completed_id, result, cost, worker_id=self.worker_id
                    )
                else:
                    if self.result_callback:
                        self.result_callback(result)
                    self.repository.complete_item(job_id, completed_id, result, cost, worker_id=self.worker_id)
            self._record_processed()

        try:
            while not self.stop_event.is_set() or futures:
                if self.shutdown_deadline is not None and time.monotonic() >= self.shutdown_deadline:
                    forced_shutdown = bool(futures)
                    break
                job = self.repository.get(job_id)
                if job is None or job["status"] in {
                    "cancelled",
                    "completed",
                    "completed_with_errors",
                    "failed",
                    "paused",
                    "budget_exceeded",
                }:
                    break

                if job["status"] == "pausing" and not futures:
                    self.repository.acknowledge_pause(job_id)
                    break

                budget = job["budget_limit"]
                at_limit = budget is not None and float(budget) > 0 and float(job["spent"]) >= float(budget)
                if at_limit and not futures:
                    if self._finalize_if_done(job_id):
                        break
                    self.repository.transition(
                        job_id, {"running", "retrying"}, "budget_exceeded", "budget_exceeded"
                    )
                    break

                if (
                    not timeout_triggered and not at_limit
                    and not self.stop_event.is_set()
                    and job["status"] in {"running", "retrying"}
                    and len(futures) < dispatch_capacity
                    and (self.max_items_per_run is None or claimed_count < self.max_items_per_run)
                ):
                    capacity = dispatch_capacity - len(futures)
                    if self.max_items_per_run is not None:
                        capacity = min(capacity, self.max_items_per_run - claimed_count)
                    claimed = self.repository.claim(job_id, self.worker_id, capacity)
                    claimed_count += len(claimed)
                    for position, item in enumerate(claimed):
                        started = time.monotonic()
                        accepted: Future[bool] = Future()
                        try:
                            future = executor.submit(process_timed, item, accepted)
                        except Exception:
                            accepted.set_result(False)
                            self._defer_unstarted(claimed[position:])
                            LOGGER.exception("背景執行緒未啟動，未送出項目已歸還")
                            break
                        accepted.set_result(True)
                        futures[future] = (str(item["id"]), started)
                    self.max_observed_futures = max(self.max_observed_futures, len(futures))

                if not futures:
                    if self._finalize_if_done(job_id):
                        break
                    # 可能正在等待指數退避；單次執行先交還 Scheduler。
                    break

                wait_timeout = min(30, self.timeout_seconds or 30)
                if self.shutdown_deadline is not None:
                    wait_timeout = min(wait_timeout, max(0.0, self.shutdown_deadline - time.monotonic()))
                done, _ = wait(futures, timeout=wait_timeout, return_when=FIRST_COMPLETED)
                if self.timeout_seconds:
                    with finished_lock:
                        observed_at = time.monotonic()
                        expired = [
                            future
                            for future, (item_id, started) in futures.items()
                            if finished_at.get(item_id, observed_at) - started >= self.timeout_seconds
                        ]
                    for future in expired:
                        timed_out.add(future)
                        timeout_triggered = True
                        # Thread 無法被安全強制終止；停止 claim、要求 cooperative
                        # cancellation，並持續追蹤 Future 到真正完成。
                        self.request_stop()
                if not done:
                    if self.shutdown_deadline is not None and time.monotonic() >= self.shutdown_deadline:
                        forced_shutdown = bool(futures)
                        break
                    self.repository.renew_leases(job_id, self.worker_id)
                    last_lease_renewal = time.monotonic()
                    continue
                for future in done:
                    item_id, _started = futures.pop(future)
                    consume(future, item_id)
                if time.monotonic() - last_lease_renewal >= self.LEASE_RENEWAL_INTERVAL_SECONDS:
                    self.repository.renew_leases(job_id, self.worker_id)
                    last_lease_renewal = time.monotonic()

            # Graceful stop drains in-flight work only until the SIGTERM budget.
            # A queued Future can be cancelled and retried.  A running Future
            # cannot be killed safely; fence it as terminal/ambiguous so its
            # late side effects cannot be followed by a duplicate retry.
            if futures:
                # The drain must always be bounded.  request_stop() sets
                # shutdown_deadline, but the soft timeout_seconds path sets
                # stop_event directly without one; passing timeout=None there
                # blocked the worker forever on a hung thread, so the container
                # stayed alive, kept its lease and processed nothing.
                if self.shutdown_deadline is None:
                    self.shutdown_deadline = time.monotonic() + self.SHUTDOWN_DRAIN_SECONDS
                remaining = max(0.0, self.shutdown_deadline - time.monotonic())
                done, _pending = wait(futures, timeout=remaining)
                for future in done:
                    item_id, _started = futures.pop(future)
                    consume(future, item_id)
                if futures:
                    forced_shutdown = True
                    for future, (item_id, _started) in list(futures.items()):
                        if future.done():
                            futures.pop(future, None)
                            consume(future, item_id)
                            continue
                        cancelled = future.cancel()
                        futures.pop(future, None)
                        self._record_failure(
                            job_id,
                            item_id,
                            RuntimeError("worker shutdown drain deadline exceeded")
                            if cancelled
                            else JobShutdownAmbiguousError(
                                "worker shutdown reached a running item before it completed"
                            ),
                        )
                        self._record_processed()
            job = self.repository.get(job_id)
            if job is not None and job["status"] == "pausing":
                self.repository.acknowledge_pause(job_id)
            self._finalize_if_done(job_id)
        finally:
            executor.shutdown(wait=not forced_shutdown, cancel_futures=forced_shutdown)
