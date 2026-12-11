"""任务型屏幕公共基类（N2 / P2.30）。

承载 ``TaskService`` 注入、订阅/退订生命周期、UI 线程派发与统一错误提示；
子类只需组合 ``TaskProgressPanel`` 并实现自己的 compose，不重复写订阅逻辑。
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from textual.screen import Screen

from src.core.task_service import TaskJob, TaskService, TaskStatus
from src.ui.utils.async_worker_mixin import (
    AsyncWorkerMixin,
    bind_ui_context,
    call_on_ui_thread,
    report_task_failure,
)
from src.ui.widgets.task_progress_panel import TaskProgressPanel


class BaseTaskScreen(AsyncWorkerMixin, Screen):
    """任务中心、操作历史、批量进度页的公共父类。"""

    def __init__(self, task_service: Optional[TaskService] = None, **kwargs: Any):
        super().__init__(**kwargs)
        self._task_service = task_service
        self._unsubscribe: Optional[Callable[[], None]] = None

    @property
    def task_service(self) -> TaskService:
        """注入优先；未注入时懒加载单例，避免构造屏幕就触碰配置/DB。"""
        if self._task_service is None:
            self._task_service = TaskService.get_instance()
        return self._task_service

    @task_service.setter
    def task_service(self, value: Optional[TaskService]) -> None:
        self._task_service = value

    def subscribe_tasks(self) -> None:
        if self._unsubscribe is None:
            self._unsubscribe = self.task_service.subscribe(self.on_task_updated)

    def on_mount(self) -> None:
        bind_ui_context(self)
        self.subscribe_tasks()

    def on_unmount(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None

    def on_task_updated(self, job: TaskJob) -> None:
        """订阅回调运行在 worker 线程，统一派发回 UI 线程再操作组件。"""
        call_on_ui_thread(self, self._apply_task_update, job)

    def _apply_task_update(self, job: TaskJob) -> None:
        for panel in self.query(TaskProgressPanel):
            if getattr(panel, "_task_id", None) in (None, job.id):
                panel.update_from_task(job)
        if job.status == TaskStatus.FAILED:
            report_task_failure(self, job)

    def on_task_failed(self, job: TaskJob) -> None:
        """失败提示已由 ``_apply_task_update`` 统一处理，避免重复弹提示。"""
        return None

    def bind_task(self, task_id: str) -> Optional[TaskJob]:
        """把任务绑定到本屏幕的所有进度面板。"""
        bound: Optional[TaskJob] = None
        for panel in self.query(TaskProgressPanel):
            result = panel.bind_task(task_id)
            if bound is None:
                bound = result
        return bound
