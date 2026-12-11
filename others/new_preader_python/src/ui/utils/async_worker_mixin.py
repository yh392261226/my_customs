"""异步任务启动 mixin（N2 / P2.27）。

替换散落的 ``asyncio.create_task(sync_func())`` / ``threading.Thread``：
统一走 ``TaskService``（唯一调度源），统一异常包装、完成回调、UI 线程派发
与 ``_mark_changed()``。本类只做薄封装，不实现线程逻辑。
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Optional

from src.core.task_service import TaskJob, TaskService, TaskStatus, TaskWorker
from src.utils.error_codes import ErrorCode, describe

TERMINAL = frozenset(
    {TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED}
)


def bind_ui_context(host: Any) -> None:
    """在 UI 线程缓存 app 引用，供后台回调派发回 UI 线程。

    Textual 的 ``app`` 依赖线程上下文，worker 线程直接取可能拿不到；
    因此在提交任务前（必然是 UI 线程）先缓存一次。
    """
    host._ui_app = getattr(host, "app", None)


def call_on_ui_thread(host: Any, callback: Callable[..., None], *args: Any) -> None:
    """把回调派发到 UI 线程（非阻塞）。

    ``App.call_from_thread`` 会阻塞等待结果，若 UI 线程同时在 ``join`` worker
    就会死锁；``call_later`` 基于线程安全的 ``post_message``，不会阻塞。
    纯逻辑宿主（无 Textual app）直接同步执行，便于单元测试。
    """
    app = getattr(host, "_ui_app", None)
    if app is not None:
        try:
            if app.call_later(callback, *args):
                return
        except Exception:
            pass
    callback(*args)


def report_task_failure(host: Any, job: TaskJob) -> None:
    """统一失败提示文案（公共函数，供 mixin 与屏幕基类共用）。"""
    info = job.error_info
    code = info.code if info is not None else ErrorCode.UNKNOWN.value
    notify = getattr(host, "notify", None)
    if callable(notify):
        notify(f"任务失败：{describe(code)}", severity="error")


class AsyncWorkerMixin:
    """宿主需提供 ``task_service`` 属性或 ``get_task_service()``。"""

    task_service: Optional[TaskService] = None

    def get_task_service(self) -> TaskService:
        service = getattr(self, "task_service", None)
        return service if service is not None else TaskService.get_instance()

    def on_task_failed(self, job: TaskJob) -> None:
        """失败钩子：默认统一提示；``BaseTaskScreen`` 覆盖以避免重复提示。"""
        report_task_failure(self, job)

    def run_task(
        self,
        kind: str,
        worker: TaskWorker,
        *,
        on_success: Optional[Callable[[TaskJob], None]] = None,
        on_failure: Optional[Callable[[TaskJob], None]] = None,
        mark_changed: bool = True,
        concurrency_key: Optional[str] = None,
    ) -> TaskJob:
        """提交一个后台任务，并在终态统一回调宿主。"""
        service = self.get_task_service()
        bind_ui_context(self)
        state: dict[str, Any] = {"job": None, "unsubscribe": None, "done": False}
        lock = threading.Lock()

        def finish(job: TaskJob) -> None:
            with lock:
                if state["done"]:
                    return
                state["done"] = True
            unsubscribe = state["unsubscribe"]
            if unsubscribe is not None:
                unsubscribe()
            if mark_changed:
                marker = getattr(self, "_mark_changed", None)
                if callable(marker):
                    marker()
            if job.status == TaskStatus.SUCCEEDED:
                if on_success is not None:
                    on_success(job)
            elif on_failure is not None:
                on_failure(job)
            else:
                self.on_task_failed(job)

        def on_update(job: TaskJob) -> None:
            expected = state["job"]
            if expected is None or job.id != expected.id or job.status not in TERMINAL:
                return
            call_on_ui_thread(self, finish, job)

        state["unsubscribe"] = service.subscribe(on_update)
        job = service.submit(kind, {}, worker, concurrency_key=concurrency_key)
        state["job"] = job
        # submit 会在返回前启动线程；极快的 worker 可能已发出终态通知，
        # 那时 state["job"] 尚未赋值，通知会被忽略，这里补一次终态检查。
        latest = service.get(job.id)
        if latest is not None and latest.status in TERMINAL:
            on_update(latest)
        return job


def run_proxy_check(host: Any, proxy_config: Any,
                    on_result: Callable[..., None]) -> Any:
    """P3.11：代理探测统一入口。

    提交到 ``TaskService`` 唯一调度源，终态回调已在 UI 线程（``run_task``
    的 ``call_on_ui_thread``）执行，界面只负责渲染 ``ProxyCheckResult``。
    """
    from src.utils.network_checker import ProxyCheckWorker

    worker = ProxyCheckWorker(proxy_config)

    def done(job: TaskJob) -> None:
        on_result(worker.result)

    return host.run_task("proxy_check", worker, on_success=done,
                         on_failure=done, mark_changed=False)
