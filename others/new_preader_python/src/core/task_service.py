"""统一任务服务（N2 / P2.4–P2.11）。

任务是状态、并发、取消、暂停、进度、失败原因与重试的**单一数据源**：
UI 只调用 ``TaskService`` 并订阅变化，不自己起线程；worker 只面向
``TaskContext`` 接口编程，不接触数据库与信号量。

设计约束（对应计划 0.4）：
* A3 依赖注入：``TaskRepository`` 由构造函数注入，测试可换内存实现。
* A4 单一数据源：列清单来自 ``TASK_JOBS_SCHEMA``，运行状态只从仓储读取。
* A5 抽象边界：worker 用 ``TaskWorker`` Protocol，持久化用 ``TaskRepository`` ABC。
* A7 纯函数：payload 序列化、错误 JSON、行映射均为无副作用函数。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple

from src.core.database_manager import TASK_JOBS_SCHEMA
from src.utils.error_codes import (
    ErrorCode,
    describe,
    is_retryable,
    normalize_error_code,
)
from src.utils.logger import get_logger

logger = get_logger(__name__)


def now_iso() -> str:
    """返回当前时间的 ISO 字符串（纯函数，便于测试注入时钟时替换）。"""
    return datetime.now().isoformat()


def resolve_global_concurrency(config: Any, default: int = 4) -> int:
    """从配置读取全局并发上限（纯函数；缺项或非法值回退默认值）。

    N3 / P3.8：``crawler.global_concurrency`` 是全局并发的唯一配置来源，
    ``TaskService.get_instance()`` 与配置校验共用这一段解析逻辑。
    """
    fallback = max(1, int(default))
    if not isinstance(config, dict):
        return fallback
    crawler = config.get("crawler", {})
    value = (
        crawler.get("global_concurrency", default)
        if isinstance(crawler, dict) else default
    )
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return fallback


def serialize_payload(payload: Any) -> str:
    """把任务参数序列化为 JSON 字符串（纯函数）。"""
    if isinstance(payload, str):
        return payload
    return json.dumps(payload, ensure_ascii=False, default=str)


def deserialize_payload(payload: Optional[str]) -> Any:
    """把任务参数还原为 Python 对象，非法 JSON 时返回原始字符串（纯函数）。"""
    if not payload:
        return {}
    try:
        return json.loads(payload)
    except (ValueError, TypeError):
        return payload


class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STATUSES = frozenset(
    {TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED}
)

# 决策记录（P2.5）：进程重启后残留的 pending/running 统一标记为 failed，
# 错误码 INTERRUPTED 且 retryable=False。原因是 worker 是进程内回调、无法跨进程
# 持久化，标成可重试会产生永远无法执行的任务；调用方需重新 submit。
INTERRUPTED_ERROR = ErrorCode.INTERRUPTED.value


class TaskError(Exception):
    """结构化失败原因。

    既可由 worker 抛出（``except TaskError`` 捕获），也可序列化进
    ``task_jobs.error``；避免「数据类 + 异常包装类」两套重复定义。
    """

    def __init__(self, code: str, message: str = "", retryable: bool = False):
        normalized = normalize_error_code(code).value
        message = message or describe(normalized)
        super().__init__(f"{normalized}: {message}")
        self.code = normalized
        self.message = message
        self.retryable = retryable

    def to_json(self) -> str:
        return json.dumps(
            {"code": self.code, "message": self.message, "retryable": self.retryable},
            ensure_ascii=False,
        )

    @classmethod
    def from_json(cls, raw: Optional[str]) -> Optional["TaskError"]:
        if not raw:
            return None
        try:
            data = json.loads(raw)
            return cls(
                code=str(data.get("code", ErrorCode.UNKNOWN.value)),
                message=str(data.get("message", "")),
                retryable=(
                    bool(data["retryable"])
                    if "retryable" in data
                    else is_retryable(data.get("code"))
                ),
            )
        except (ValueError, TypeError):
            return None


@dataclass
class TaskJob:
    """任务快照，与 ``TASK_JOBS_SCHEMA`` 的列一一对应。"""

    id: str
    kind: str
    status: TaskStatus = TaskStatus.PENDING
    payload: str = "{}"
    progress: float = 0.0
    total: int = 0
    message: str = ""
    error: Optional[str] = None
    created_at: str = ""
    updated_at: str = ""
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    retry_count: int = 0
    concurrency_key: Optional[str] = None

    @property
    def payload_obj(self) -> Any:
        return deserialize_payload(self.payload)

    @property
    def error_info(self) -> Optional[TaskError]:
        return TaskError.from_json(self.error)


def job_from_row(row: Any) -> TaskJob:
    """把 ``sqlite3.Row`` 映射为 ``TaskJob``（纯函数）。"""
    return TaskJob(
        id=row["id"],
        kind=row["kind"],
        status=TaskStatus(row["status"]),
        payload=row["payload"] or "{}",
        progress=row["progress"] or 0.0,
        total=row["total"] or 0,
        message=row["message"] or "",
        error=row["error"],
        created_at=row["created_at"] or "",
        updated_at=row["updated_at"] or "",
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        retry_count=row["retry_count"] or 0,
        concurrency_key=row["concurrency_key"],
    )


def job_to_params(job: TaskJob) -> Tuple[Any, ...]:
    """按 ``TASK_JOBS_SCHEMA`` 的列顺序生成写入参数（纯函数）。"""
    return (
        job.id,
        job.kind,
        job.status.value,
        job.payload,
        job.progress,
        job.total,
        job.message,
        job.error,
        job.created_at,
        job.updated_at,
        job.started_at,
        job.finished_at,
        job.retry_count,
        job.concurrency_key,
    )


class TaskCancelled(Exception):
    """worker 在 checkpoint 检测到取消时抛出。"""


class TaskRepository(ABC):
    """任务持久化接口；UI/服务只面向该抽象，不直接拼 SQL。"""

    @abstractmethod
    def save(self, job: TaskJob) -> None:
        """插入或更新任务（按 id UPSERT）。"""

    @abstractmethod
    def get(self, task_id: str) -> Optional[TaskJob]:
        """按 id 读取任务。"""

    @abstractmethod
    def list(self, status: Optional[TaskStatus] = None) -> List[TaskJob]:
        """列出任务，可按状态过滤。"""

    @abstractmethod
    def mark_interrupted(self, error: TaskError) -> int:
        """把残留的 pending/running 标记为失败，返回受影响行数。"""


class SQLiteTaskRepository(TaskRepository):
    """基于 ``task_jobs`` 表的仓储，表结构复用 ``TASK_JOBS_SCHEMA``。"""

    def __init__(self, db_path: str):
        self._db_path = db_path
        self._lock = threading.RLock()
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _execute(
        self,
        sql: str,
        params: Tuple[Any, ...] = (),
        *,
        fetch: str = "none",
    ) -> Any:
        """统一的 SQL 执行入口：负责事务提交与连接关闭，避免句柄泄漏。"""
        conn = self._connect()
        try:
            with conn:
                cursor = conn.execute(sql, params)
                if fetch == "one":
                    return cursor.fetchone()
                if fetch == "all":
                    return cursor.fetchall()
                return cursor.rowcount
        finally:
            conn.close()

    def _ensure_schema(self) -> None:
        with self._lock:
            self._execute(TASK_JOBS_SCHEMA.create_table_sql())
            for index_sql in TASK_JOBS_SCHEMA.create_index_sqls():
                self._execute(index_sql)

    def save(self, job: TaskJob) -> None:
        """复用 ``TableSchema.upsert_sql``，列清单只来自 schema。"""
        sql = TASK_JOBS_SCHEMA.upsert_sql(("id",), ("created_at",))
        with self._lock:
            self._execute(sql, job_to_params(job))

    def get(self, task_id: str) -> Optional[TaskJob]:
        with self._lock:
            row = self._execute(
                "SELECT * FROM task_jobs WHERE id = ?", (task_id,), fetch="one"
            )
        return job_from_row(row) if row else None

    def list(self, status: Optional[TaskStatus] = None) -> List[TaskJob]:
        sql = "SELECT * FROM task_jobs"
        params: Tuple[Any, ...] = ()
        if status is not None:
            sql += " WHERE status = ?"
            params = (status.value,)
        sql += " ORDER BY created_at DESC, id DESC"
        with self._lock:
            rows = self._execute(sql, params, fetch="all")
        return [job_from_row(row) for row in rows]

    def mark_interrupted(self, error: TaskError) -> int:
        timestamp = now_iso()
        with self._lock:
            return self._execute(
                "UPDATE task_jobs SET status = ?, error = ?, message = ?, "
                "updated_at = ?, finished_at = ? WHERE status IN ('pending', 'running')",
                (
                    TaskStatus.FAILED.value,
                    error.to_json(),
                    "进程重启，任务未完成",
                    timestamp,
                    timestamp,
                ),
            )


class TaskWorker(Protocol):
    """所有后台任务统一面向该接口：只拿到 ``TaskContext``。"""

    def __call__(self, context: "TaskContext") -> Any: ...


class TaskContext:
    """worker 与任务服务之间的唯一交互面：取消、暂停安全点、进度上报。"""

    def __init__(
        self,
        service: "TaskService",
        task_id: str,
        cancel_event: threading.Event,
        pause_event: threading.Event,
    ):
        self._service = service
        self._task_id = task_id
        self._cancel_event = cancel_event
        self._pause_event = pause_event

    @property
    def task_id(self) -> str:
        return self._task_id

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def raise_if_cancelled(self) -> None:
        if self.is_cancelled():
            raise TaskCancelled(self._task_id)

    def checkpoint(self) -> None:
        """安全检查点：先检查取消，再等待恢复，再检查取消。"""
        self.raise_if_cancelled()
        while self._pause_event.is_set() and not self._cancel_event.is_set():
            time.sleep(0.02)
        self.raise_if_cancelled()

    def update_progress(
        self,
        done: float,
        total: Optional[int] = None,
        message: Optional[str] = None,
    ) -> None:
        self._service.update_progress(self._task_id, done, total, message)


Subscriber = Callable[[TaskJob], None]


class TaskService:
    """任务状态、并发、生命周期与订阅的唯一入口。

    Args:
        repository: 注入的持久化实现（A3）。
        global_limit: 全局并发上限。
        key_limits: ``concurrency_key`` 到并发上限的映射。
        auto_recover: 构造时是否把残留 pending/running 标记为失败（P2.5）。
    """

    DEFAULT_KEY_LIMITS: Dict[str, int] = {"crawl": 2, "batch_write": 1}
    DEFAULT_KEY_LIMIT = 1
    GLOBAL_LIMIT = 4

    _instance: Optional["TaskService"] = None

    def __init__(
        self,
        repository: TaskRepository,
        *,
        global_limit: int = GLOBAL_LIMIT,
        key_limits: Optional[Dict[str, int]] = None,
        auto_recover: bool = True,
    ):
        self._repository = repository
        self._global_semaphore = threading.Semaphore(global_limit)
        self._key_limits = dict(key_limits or self.DEFAULT_KEY_LIMITS)
        self._key_semaphores: Dict[str, threading.Semaphore] = {}
        self._lock = threading.RLock()
        self._cancel_events: Dict[str, threading.Event] = {}
        self._pause_events: Dict[str, threading.Event] = {}
        self._workers: Dict[str, TaskWorker] = {}
        self._subscribers: List[Subscriber] = []
        self._threads: Dict[str, threading.Thread] = {}
        if auto_recover:
            recovered = self._repository.mark_interrupted(
                TaskError(
                    code=INTERRUPTED_ERROR,
                    message="进程重启，任务未完成；worker 不跨进程保留",
                    retryable=False,
                )
            )
            if recovered:
                logger.info(f"已标记 {recovered} 个中断任务为失败")

    @classmethod
    def get_instance(cls) -> "TaskService":
        """应用级单例；测试请直接 ``TaskService(repository)`` 构造。"""
        if cls._instance is None:
            from src.config.config_manager import ConfigManager

            config = ConfigManager.get_instance().get_config()
            db_path = os.path.expanduser(config["paths"]["database"])
            # P3.8：全局上限由配置提供，但仍只创建一个单例，避免 UI 与爬取
            # 各自持有 TaskService 导致任务中心查不到任务。
            global_limit = resolve_global_concurrency(config, cls.GLOBAL_LIMIT)
            cls._instance = cls(
                SQLiteTaskRepository(db_path), global_limit=global_limit
            )
        return cls._instance

    def _key_semaphore(self, key: str) -> threading.Semaphore:
        with self._lock:
            if key not in self._key_semaphores:
                self._key_semaphores[key] = threading.Semaphore(
                    max(1, self._key_limits.get(key, self.DEFAULT_KEY_LIMIT))
                )
            return self._key_semaphores[key]

    def subscribe(self, callback: Subscriber) -> Callable[[], None]:
        """订阅任务变化，返回取消订阅函数。"""
        with self._lock:
            self._subscribers.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                if callback in self._subscribers:
                    self._subscribers.remove(callback)

        return unsubscribe

    def _notify(self, job: TaskJob) -> None:
        with self._lock:
            subscribers = tuple(self._subscribers)
        for callback in subscribers:
            try:
                callback(job)
            except Exception as exc:  # 订阅者异常不能影响任务状态
                logger.warning(f"任务订阅回调失败: {exc}")

    def _transition(self, task_id: str, status: TaskStatus, **changes: Any) -> Optional[TaskJob]:
        with self._lock:
            job = self._repository.get(task_id)
            if job is None:
                return None
            # 已取消/已完成的任务不允许被 worker 的后续结果覆盖
            if job.status in TERMINAL_STATUSES and job.status != status:
                return job
            for name, value in changes.items():
                if not hasattr(job, name):
                    raise AttributeError(f"TaskJob 没有字段 {name}")
                setattr(job, name, value)
            job.status = status
            job.updated_at = now_iso()
            self._repository.save(job)
            self._notify(job)
            return job

    def update_progress(
        self,
        task_id: str,
        done: float,
        total: Optional[int] = None,
        message: Optional[str] = None,
    ) -> Optional[TaskJob]:
        """上报进度；``progress`` 统一为 0.0–1.0 的比例。"""
        with self._lock:
            job = self._repository.get(task_id)
            if job is None or job.status in TERMINAL_STATUSES:
                return None
            job.progress = float(done) / float(total) if total else float(done)
            if total is not None:
                job.total = int(total)
            if message is not None:
                job.message = message
            job.updated_at = now_iso()
            self._repository.save(job)
            self._notify(job)
            return job

    def submit(
        self,
        kind: str,
        payload: Any,
        worker: TaskWorker,
        concurrency_key: Optional[str] = None,
    ) -> TaskJob:
        """提交并启动任务，返回初始快照。"""
        timestamp = now_iso()
        job = TaskJob(
            id=uuid.uuid4().hex,
            kind=kind,
            payload=serialize_payload(payload),
            created_at=timestamp,
            updated_at=timestamp,
            concurrency_key=concurrency_key,
        )
        with self._lock:
            self._repository.save(job)
            self._cancel_events[job.id] = threading.Event()
            self._pause_events[job.id] = threading.Event()
            self._workers[job.id] = worker
            self._notify(job)
            self._start_thread(job.id)
        return job

    def _start_thread(self, task_id: str) -> None:
        thread = threading.Thread(
            target=self._run,
            args=(task_id,),
            daemon=True,
            name=f"task-{task_id[:8]}",
        )
        self._threads[task_id] = thread
        thread.start()

    def _run(self, task_id: str) -> None:
        with self._global_semaphore:
            job = self._repository.get(task_id)
            if job is None:
                return
            key = job.concurrency_key or job.kind
            with self._key_semaphore(key):
                cancel_event = self._cancel_events.setdefault(task_id, threading.Event())
                pause_event = self._pause_events.setdefault(task_id, threading.Event())
                worker = self._workers.get(task_id)
                if cancel_event.is_set():
                    return
                if worker is None:
                    self._transition(
                        task_id,
                        TaskStatus.FAILED,
                        error=TaskError(
                            ErrorCode.WORKER_MISSING.value, retryable=False
                        ).to_json(),
                        finished_at=now_iso(),
                    )
                    return

                context = TaskContext(self, task_id, cancel_event, pause_event)
                timestamp = now_iso()
                try:
                    # 提交后立刻被暂停/取消时，先在这里等待，不进入 worker
                    context.checkpoint()
                    self._transition(task_id, TaskStatus.RUNNING, started_at=now_iso())
                    worker(context)
                    if context.is_cancelled():
                        self._transition(
                            task_id, TaskStatus.CANCELLED, finished_at=timestamp,
                            message="任务已取消",
                        )
                    else:
                        self._transition(
                            task_id, TaskStatus.SUCCEEDED, progress=1.0,
                            message="任务完成", finished_at=timestamp,
                        )
                except TaskCancelled:
                    self._transition(
                        task_id, TaskStatus.CANCELLED, finished_at=now_iso(),
                        message="任务已取消",
                    )
                except TaskError as exc:
                    self._transition(
                        task_id, TaskStatus.FAILED, error=exc.to_json(),
                        message=exc.message, finished_at=now_iso(),
                    )
                except Exception as exc:
                    error = TaskError(ErrorCode.UNEXPECTED.value, str(exc), False)
                    self._transition(
                        task_id, TaskStatus.FAILED, error=error.to_json(),
                        message=error.message, finished_at=now_iso(),
                    )

    def cancel(self, task_id: str) -> Optional[TaskJob]:
        """设置取消令牌并立即把状态置为 cancelled。"""
        with self._lock:
            job = self._repository.get(task_id)
            if job is None:
                return None
            event = self._cancel_events.setdefault(task_id, threading.Event())
            event.set()
            if job.status not in TERMINAL_STATUSES:
                return self._transition(
                    task_id, TaskStatus.CANCELLED, finished_at=now_iso(),
                    message="任务已取消",
                )
            return job

    def pause(self, task_id: str) -> Optional[TaskJob]:
        with self._lock:
            job = self._repository.get(task_id)
            if job is None or job.status not in (TaskStatus.PENDING, TaskStatus.RUNNING):
                return job
            self._pause_events.setdefault(task_id, threading.Event()).set()
            return self._transition(task_id, TaskStatus.PAUSED, message="任务已暂停")

    def resume(self, task_id: str) -> Optional[TaskJob]:
        with self._lock:
            job = self._repository.get(task_id)
            if job is None or job.status != TaskStatus.PAUSED:
                return job
            self._pause_events.setdefault(task_id, threading.Event()).clear()
            return self._transition(task_id, TaskStatus.RUNNING, message="任务已恢复")

    def retry(self, task_id: str) -> Optional[TaskJob]:
        """只重试 retryable 的失败任务，保留原 payload 并累加 retry_count。"""
        with self._lock:
            job = self._repository.get(task_id)
            if job is None or job.status != TaskStatus.FAILED:
                return None
            info = job.error_info
            if info is None or not info.retryable:
                return None
            if task_id not in self._workers:
                return None
            job.retry_count += 1
            job.status = TaskStatus.PENDING
            job.error = None
            job.progress = 0.0
            job.message = ""
            job.started_at = None
            job.finished_at = None
            job.updated_at = now_iso()
            self._repository.save(job)
            self._cancel_events[task_id] = threading.Event()
            self._pause_events[task_id] = threading.Event()
            self._notify(job)
            self._start_thread(task_id)
            return job

    def get(self, task_id: str) -> Optional[TaskJob]:
        return self._repository.get(task_id)

    def list(self, status: Optional[TaskStatus] = None) -> List[TaskJob]:
        return self._repository.list(status)

    def join(self, task_id: str, timeout: float = 5.0) -> None:
        """等待任务线程结束；主要供验证脚本与优雅退出使用。"""
        thread = self._threads.get(task_id)
        if thread is not None:
            thread.join(timeout=timeout)
