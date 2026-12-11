"""统一任务进度面板（N2 / P2.20）。

状态、阶段进度、消息与取消/暂停/恢复/重试按钮集中在此；数据源只有
``TaskService``。``StatusBadge`` 负责状态文案与配色，避免重复映射。
"""

from __future__ import annotations

from typing import Any, ClassVar, Dict, Optional

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Button, ProgressBar, Static

from src.core.task_service import TaskJob, TaskService
from src.ui.widgets.status_badge import StatusBadge


class TaskAction(Message):
    def __init__(self, action: str, task_id: Optional[str]) -> None:
        super().__init__()
        self.action = action
        self.task_id = task_id


class TaskProgressPanel(Vertical):
    """绑定单个任务；按钮动作转发给 ``TaskService`` 并发出 ``TaskAction``。"""

    ACTIONS: ClassVar[Dict[str, str]] = {
        "task-cancel": "cancel",
        "task-pause": "pause",
        "task-resume": "resume",
        "task-retry": "retry",
    }

    DEFAULT_CSS = """
    /* 面板自身按内容收缩：显式固定子元素高度，避免宿主页面里
       Horizontal / 1fr 规则把按钮行撑满剩余空间，进而挤掉列表区域。
       HOTFIX-UI03：空闲时隐藏，绑定任务后由 bind_task / update_from_task 显示，
       避免「等待中 / 等待任务 / 0%」常驻占用批量操作页的列表空间。 */
    TaskProgressPanel {
        height: auto;
        max-height: 7;
        display: none;
    }
    TaskProgressPanel #task-status { height: 1; }
    TaskProgressPanel #task-message { height: 1; }
    TaskProgressPanel ProgressBar { width: 1fr; height: 1; }
    TaskProgressPanel #task-actions { height: 3; width: 1fr; }
    TaskProgressPanel #task-actions Button {
        height: 3;
        min-width: 8;
        margin: 0 1;
    }
    """

    def __init__(self, task_service: Optional[TaskService] = None, **kwargs: Any):
        super().__init__(**kwargs)
        self.task_service = task_service
        self._task_id: Optional[str] = None

    def compose(self) -> ComposeResult:
        yield StatusBadge("pending", id="task-status")
        yield Static("等待任务", id="task-message")
        yield ProgressBar(total=100, show_eta=False, id="task-progress")
        with Horizontal(id="task-actions"):
            yield Button("取消", id="task-cancel")
            yield Button("暂停", id="task-pause")
            yield Button("恢复", id="task-resume")
            yield Button("重试", id="task-retry")

    def on_mount(self) -> None:
        if self._task_id is not None and self.task_service is not None:
            job = self.task_service.get(self._task_id)
            if job is not None:
                self._render_task(job)

    def bind_task(self, task_id: str) -> Optional[TaskJob]:
        self._task_id = task_id
        self.display = True
        service = self.task_service
        job = service.get(task_id) if service is not None else None
        if job is not None:
            self.update_from_task(job)
        return job

    def update_from_task(self, job: TaskJob) -> None:
        """未挂载时只记录任务号，挂载后由 ``on_mount`` 补齐一次渲染。"""
        self._task_id = job.id
        self.display = True
        if self.is_mounted:
            self._render_task(job)

    def _render_task(self, job: TaskJob) -> None:
        percent = max(0, min(100, int(job.progress * 100)))
        self.query_one("#task-status", StatusBadge).set_status(job.status)
        self.query_one("#task-progress", ProgressBar).update(
            total=100, progress=percent
        )
        info = job.error_info
        suffix = f" · {info.code}" if info else ""
        self.query_one("#task-message", Static).update(
            f"{job.message or job.kind} ({percent}%){suffix}"
        )

    def on_button_pressed(self, event: Button.Pressed) -> None:
        action = self.ACTIONS.get(event.button.id or "")
        if not action or self._task_id is None:
            return
        service = self.task_service
        if service is not None:
            getattr(service, action)(self._task_id)
        self.post_message(TaskAction(action, self._task_id))
