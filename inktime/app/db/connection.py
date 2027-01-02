from __future__ import annotations

from contextlib import contextmanager
import logging
from pathlib import Path
import random
import re
import sqlite3
import threading
import time
from typing import IO, Iterator

from inktime.app.core.errors import ApplicationError
from inktime.app.core.locks import fcntl
from inktime.app.core.logging import log_event, should_log_rate_limited


LOGGER = logging.getLogger(__name__)


_LEADING_COMMENTS = re.compile(r"\A(?:\s+|--[^\n]*(?:\n|\Z)|/\*.*?\*/)*", re.DOTALL)
_WRITE_KEYWORDS = {
    "ALTER",
    "ANALYZE",
    "ATTACH",
    "BEGIN",
    "COMMIT",
    "CREATE",
    "DELETE",
    "DETACH",
    "DROP",
    "INSERT",
    "REINDEX",
    "RELEASE",
    "REPLACE",
    "ROLLBACK",
    "SAVEPOINT",
    "UPDATE",
    "VACUUM",
}
_READ_KEYWORDS = {"EXPLAIN", "SELECT", "VALUES"}
_WITH_WRITE = re.compile(r"\b(?:INSERT|UPDATE|DELETE|REPLACE)\b", re.IGNORECASE)
_READ_PRAGMA_ARGUMENTS = {
    "foreign_key_list",
    "index_info",
    "index_list",
    "index_xinfo",
    "table_info",
    "table_xinfo",
}
_ACTION_PRAGMAS = {"incremental_vacuum", "optimize", "shrink_memory", "wal_checkpoint"}
_MASK_SQL = re.compile(
    r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|--[^\n]*(?:\n|\Z)|/\*.*?\*/",
    re.DOTALL,
)


class RuntimeLockError(RuntimeError):
    """資料庫仍被 InkTime 程序使用，不能執行離線還原。"""


class ManagedConnection(sqlite3.Connection):
    """在 SQLite 本身的單一 writer 限制外，再加上跨程序公平寫入邊界。

    WAL reader 不會取得此鎖；第一個寫入 statement 取得鎖並持有至交易
    COMMIT／ROLLBACK。既有 Repository 即使仍使用 ``session()``，也不會讓
    Web、Worker 與 Scheduler 在不同程序任意競爭寫入。
    """

    _writer_lock_path: Path | None = None
    _writer_timeout_seconds: float = 10.0
    _writer_lock_file: IO[bytes] | None = None

    def configure_writer_lock(
        self,
        path: Path,
        timeout_seconds: float,
        metrics: dict[str, float | int],
        metrics_lock: threading.Lock,
    ) -> None:
        self._writer_lock_path = path
        self._writer_timeout_seconds = timeout_seconds
        self._writer_guard = threading.RLock()
        self._writer_metrics = metrics
        self._writer_metrics_lock = metrics_lock

    @staticmethod
    def _requires_writer(sql: str) -> bool:
        """Fail closed for unknown statements while keeping known reads lock-free.

        Legacy callers use ``session()`` directly, so this boundary must handle
        comments, CTE writes and multi-statement scripts without relying on each
        repository remembering to opt in.
        """

        statements: list[str] = []
        pending = ""
        for character in sql:
            pending += character
            if character == ";" and sqlite3.complete_statement(pending):
                statements.append(pending)
                pending = ""
        if pending.strip():
            statements.append(pending)
        for raw in statements or [sql]:
            statement = _LEADING_COMMENTS.sub("", raw).lstrip()
            if not statement:
                continue
            keyword_match = re.match(r"([A-Z]+)", statement, re.IGNORECASE)
            if keyword_match is None:
                return True
            keyword = keyword_match.group(1).upper()
            if keyword == "BEGIN" and re.fullmatch(
                r"BEGIN(?:\s+DEFERRED)?(?:\s+TRANSACTION)?\s*;?", statement.strip(), re.I
            ):
                # Deferred snapshots do not write. DML still takes the writer lock.
                continue
            if keyword in {"COMMIT", "ROLLBACK"} and re.fullmatch(
                r"(?:COMMIT|ROLLBACK)(?:\s+TRANSACTION)?\s*;?", statement.strip(), re.I
            ):
                # Write transactions already hold the lock until SQLite exits.
                continue
            if keyword in _WRITE_KEYWORDS:
                return True
            if keyword == "WITH":
                # A read-only CTE ends in SELECT/VALUES. Any DML token makes it
                # a writer; malformed or unknown CTEs fail closed.
                masked = _MASK_SQL.sub(" ", statement)
                if _WITH_WRITE.search(masked):
                    return True
                if re.search(r"\b(?:SELECT|VALUES)\b", statement, re.IGNORECASE):
                    continue
                return True
            if keyword == "PRAGMA":
                pragma = re.match(
                    r"PRAGMA\s+(?:(?:\w+)\.)?(\w+)\s*(.*)\Z",
                    statement,
                    re.IGNORECASE | re.DOTALL,
                )
                if pragma is None:
                    return True
                name, suffix = pragma.group(1).lower(), pragma.group(2).strip()
                if "=" in suffix or name in _ACTION_PRAGMAS:
                    return True
                if suffix.startswith("(") and name not in _READ_PRAGMA_ARGUMENTS:
                    return True
                continue
            if keyword not in _READ_KEYWORDS:
                return True
        return False

    def _acquire_writer(self) -> None:
        if self._writer_lock_file is not None:
            return
        if self._writer_lock_path is None:
            return
        self._writer_lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock = self._writer_lock_path.open("a+b")
        started = time.monotonic()
        deadline = time.monotonic() + self._writer_timeout_seconds
        attempt = 0
        while True:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._writer_lock_file = lock
                waited_ms = (time.monotonic() - started) * 1000
                with self._writer_metrics_lock:
                    self._writer_metrics["writer_lock_acquisitions"] += 1
                    self._writer_metrics["writer_lock_wait_ms"] += waited_ms
                    self._writer_metrics["writer_lock_wait_max_ms"] = max(
                        float(self._writer_metrics["writer_lock_wait_max_ms"]), waited_ms
                    )
                if waited_ms >= 250 and should_log_rate_limited(
                    "db-writer-wait-slow", interval_seconds=30
                ):
                    log_event(
                        LOGGER,
                        logging.WARNING,
                        "SQLite writer lock wait was slow",
                        event="db_writer_wait_slow",
                        operation="writer_lock",
                        duration_ms=int(waited_ms),
                        details={"wait_ms": round(waited_ms, 1)},
                    )
                return
            except BlockingIOError as exc:
                now = time.monotonic()
                if now >= deadline:
                    lock.close()
                    with self._writer_metrics_lock:
                        self._writer_metrics["busy_timeout_count"] += 1
                    log_event(
                        LOGGER,
                        logging.ERROR,
                        "SQLite writer lock timed out",
                        event="db_writer_lock_timeout",
                        error_code="DB-LOCK-001",
                        operation="writer_lock",
                        duration_ms=int((time.monotonic() - started) * 1000),
                        failure_class=type(exc).__name__,
                        retryable=True,
                    )
                    raise sqlite3.OperationalError("database writer lock timeout") from exc
                maximum = min(0.250, 0.005 * (2 ** min(attempt, 8)), deadline - now)
                wait_seconds = random.uniform(0.0, maximum)  # noqa: S311 - contention jitter
                with self._writer_metrics_lock:
                    self._writer_metrics["writer_lock_wait_count"] += 1
                    self._writer_metrics["writer_lock_backoff_ms"] += wait_seconds * 1000
                    bucket = (
                        "le_10ms"
                        if wait_seconds <= 0.010
                        else "le_50ms"
                        if wait_seconds <= 0.050
                        else "le_250ms"
                    )
                    self._writer_metrics[f"writer_lock_wait_{bucket}"] += 1
                time.sleep(wait_seconds)
                attempt += 1

    def _release_writer(self) -> None:
        lock = self._writer_lock_file
        if lock is None:
            return
        self._writer_lock_file = None
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        finally:
            lock.close()

    def _run_statement(self, method, sql: str, *args):
        requires_writer = self._requires_writer(sql)
        acquired_here = False
        guard = getattr(self, "_writer_guard", None)
        if guard is None:
            return method(sql, *args)
        with guard:
            if requires_writer and self._writer_lock_file is None:
                self._acquire_writer()
                acquired_here = True
            try:
                result = method(sql, *args)
            except Exception:
                if acquired_here and not self.in_transaction:
                    self._release_writer()
                raise
            if self._writer_lock_file is not None and not self.in_transaction:
                self._release_writer()
            return result

    def execute(self, sql: str, parameters=(), /):
        return self._run_statement(super().execute, sql, parameters)

    def executemany(self, sql: str, seq_of_parameters, /):
        return self._run_statement(super().executemany, sql, seq_of_parameters)

    def executescript(self, sql_script: str, /):
        return self._run_statement(super().executescript, sql_script)

    def commit(self) -> None:
        try:
            super().commit()
        finally:
            if not self.in_transaction:
                self._release_writer()

    def rollback(self) -> None:
        try:
            super().rollback()
        finally:
            if not self.in_transaction:
                self._release_writer()

    def close(self) -> None:
        try:
            super().close()
        finally:
            self._release_writer()


class Database:
    """集中管理 SQLite 連線、WAL reader 與跨程序 single-writer 設定。"""

    def __init__(self, path: Path, *, busy_timeout_ms: int = 10_000) -> None:
        self.path = path.expanduser().resolve()
        self.busy_timeout_ms = busy_timeout_ms
        self.writer_lock_path = Path(f"{self.path}.writer.lock")
        self.runtime_lock_path = Path(f"{self.path}.runtime.lock")
        self._metrics: dict[str, float | int] = {
            "writer_lock_acquisitions": 0,
            "writer_lock_wait_count": 0,
            "writer_lock_wait_ms": 0.0,
            "writer_lock_wait_max_ms": 0.0,
            "writer_lock_backoff_ms": 0.0,
            "writer_lock_wait_le_10ms": 0,
            "writer_lock_wait_le_50ms": 0,
            "writer_lock_wait_le_250ms": 0,
            "busy_timeout_count": 0,
            "long_transaction_count": 0,
            "long_transaction_max_ms": 0.0,
        }
        self._metrics_lock = threading.Lock()

    def connect(self) -> ManagedConnection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(
            self.path,
            timeout=self.busy_timeout_ms / 1000,
            isolation_level=None,
            check_same_thread=False,
            factory=ManagedConnection,
        )
        connection.row_factory = sqlite3.Row
        # Bootstrap connection-local PRAGMAs before enabling the legacy writer
        # detector. Runtime PRAGMA writes still pass through the guard, while a
        # connection opened inside an existing transaction cannot self-deadlock.
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA wal_autocheckpoint = 1000")
        # Limit retained space after reset. A live reader may still pin the WAL.
        connection.execute("PRAGMA journal_size_limit = 67108864")
        # Paid-operation checkpoints and accepted analysis must survive power loss.
        # FULL syncs each WAL commit; NORMAL may lose recently committed rows.
        connection.execute("PRAGMA synchronous = FULL")
        connection.configure_writer_lock(
            self.writer_lock_path,
            self.busy_timeout_ms / 1000,
            self._metrics,
            self._metrics_lock,
        )
        return connection

    @contextmanager
    def session(self) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def transaction(
        self, *, immediate: bool = True, operation: str = "repository_write", schema_rebuild: bool = False
    ) -> Iterator[sqlite3.Connection]:
        """所有多步驟寫入共用的 rollback-safe 交易入口。"""

        if schema_rebuild and operation != "schema_migration":
            raise ValueError("Schema rebuild is restricted to migrations")
        with self.session() as connection:
            started = time.monotonic()
            if schema_rebuild:
                connection.execute("PRAGMA foreign_keys=OFF")
            connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            try:
                yield connection
                if schema_rebuild and connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise sqlite3.IntegrityError("Schema migration failed foreign key validation")
            except Exception as exc:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                category = (
                    operation if re.fullmatch(r"[a-z0-9_.-]{1,64}", operation) else "repository_write"
                )
                if not isinstance(exc, ApplicationError) and should_log_rate_limited(
                    f"db-transaction-failed:{category}:{type(exc).__name__}",
                    interval_seconds=10,
                ):
                    log_event(
                        LOGGER,
                        logging.ERROR,
                        "SQLite transaction failed and was rolled back",
                        event="db_transaction_failed",
                        error_code="DB-TX-001",
                        operation=category,
                        duration_ms=int((time.monotonic() - started) * 1000),
                        failure_class=type(exc).__name__,
                        retryable=isinstance(exc, sqlite3.OperationalError),
                        details={"immediate": immediate},
                    )
                raise
            else:
                connection.execute("COMMIT")
            finally:
                duration_ms = (time.monotonic() - started) * 1000
                if duration_ms >= 5_000:
                    with self._metrics_lock:
                        self._metrics["long_transaction_count"] += 1
                        self._metrics["long_transaction_max_ms"] = max(
                            float(self._metrics["long_transaction_max_ms"]), duration_ms
                        )
                    category = (
                        operation if re.fullmatch(r"[a-z0-9_.-]{1,64}", operation) else "repository_write"
                    )
                    log_event(
                        LOGGER,
                        logging.WARNING,
                        "SQLite transaction was slow",
                        event="db_transaction_slow",
                        operation=category,
                        duration_ms=int(duration_ms),
                        details={"immediate": immediate},
                    )

    def observability(self) -> dict[str, float | int]:
        """回傳不含 SQL、Secret 或照片路徑的 SQLite 執行指標。"""

        with self._metrics_lock:
            snapshot = dict(self._metrics)
        wal_path = Path(f"{self.path}-wal")
        try:
            snapshot["wal_size_bytes"] = wal_path.stat().st_size
        except OSError:
            snapshot["wal_size_bytes"] = 0
        return snapshot

    def acquire_runtime_lock(self, *, exclusive: bool, blocking: bool = True) -> IO[bytes]:
        """正式程序持有 shared lock；離線還原必須取得 exclusive lock。"""

        self.runtime_lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock = self.runtime_lock_path.open("a+b")
        operation = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        if not blocking:
            operation |= fcntl.LOCK_NB
        try:
            fcntl.flock(lock.fileno(), operation)
        except BlockingIOError as exc:
            lock.close()
            raise RuntimeLockError("RESTORE-001 InkTime Web、Worker 或 Scheduler 尚未停止") from exc
        return lock

    @contextmanager
    def operation_lock(self, name: str, *, shared: bool = False):
        """Serialize controls with external submissions without holding SQLite open."""
        if not re.fullmatch(r"[a-z0-9-]+", name):
            raise ValueError("invalid database operation lock name")
        lock_path = Path(f"{self.path}.{name}.lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            yield

    def try_acquire_operation_lock(self, name: str, *, shared: bool = False) -> IO[bytes] | None:
        """Try to acquire a database-scoped cross-process maintenance lock.

        Callers that lose the race return immediately and let the lock holder
        finish the idempotent operation. The lock filename contains only the
        fixed operation name and is anchored to this resolved database path.
        """

        if not re.fullmatch(r"[a-z0-9-]+", name):
            raise ValueError("invalid database operation lock name")
        lock_path = Path(f"{self.path}.{name}.lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock = lock_path.open("a+b")
        try:
            mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
            fcntl.flock(lock.fileno(), mode | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            return None
        return lock

    def integrity_check(self, *, full: bool = False) -> str:
        pragma = "PRAGMA integrity_check" if full else "PRAGMA quick_check"
        with self.session() as connection:
            row = connection.execute(pragma).fetchone()
            result = str(row[0]) if row else "unknown"
        if result != "ok":
            log_event(
                LOGGER,
                logging.CRITICAL,
                "SQLite integrity check failed",
                event="db_integrity_failed",
                error_code="DB-INTEGRITY-001",
                operation="integrity_check",
                details={"full": full, "result": result[:256]},
            )
        return result

    def schema_version(self) -> int:
        with self.session() as connection:
            exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
            ).fetchone()
            if not exists:
                return 0
            row = connection.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()
            return int(row[0]) if row else 0
