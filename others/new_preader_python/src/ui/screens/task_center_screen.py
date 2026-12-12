"""任务中心屏幕（N8 / P8.3）。

列表与操作统一来自 ``TaskService``；公共订阅 / UI 线程派发复用
``BaseTaskScreen``，单任务进度与按钮复用 ``TaskProgressPanel``。
"""

from __future__ import annotations

from typing import Any, ClassVar, List, Optional

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal
from textual.coordinate import Coordinate
from textual.widgets import Button, DataTable, Footer, Header, Static

from src.core.task_service import TaskJob
from src.locales.i18n_manager import get_global_i18n
from src.themes.theme_manager import ThemeManager
from src.ui.screens.base_task_screen import BaseTaskScreen
from src.ui.widgets.task_progress_panel import TaskAction, TaskProgressPanel


class TaskCenterScreen(BaseTaskScreen):
    """展示任务队列，并对选中任务复用统一的暂停 / 恢复 / 重试 / 取消入口。"""

    CSS = """
    TaskCenterScreen { layout: vertical; }
    #task-center-body { height: 1fr; padding: 1 2; }
    #task-center-title { text-style: bold; height: auto; }
    #task-center-description { height: auto; color: $text-muted; padding-bottom: 1; }
    #task-center-table { height: 1fr; }
    #task-center-panel { height: auto; max-height: 7; padding-top: 1; }
    #task-center-actions { height: auto; padding-top: 1; }
    #task-center-actions Button { margin-right: 1; }
    """

    BINDINGS: ClassVar[list] = [
        Binding("r", "refresh_tasks", get_global_i18n().t("common.refresh")),
        Binding("p", "pause_selected", get_global_i18n().t("task_center.pause")),
        Binding("u", "resume_selected", get_global_i18n().t("task_center.resume")),
        Binding("e", "retry_selected", get_global_i18n().t("task_center.retry")),
        Binding("escape", "close_center", get_global_i18n().t("common.back")),
    ]

    def __init__(
        self,
        theme_manager: Optional[ThemeManager] = None,
        *,
        task_service: Any = None,
        limit: int = 100,
        **kwargs: Any,
    ):
        super().__init__(task_service=task_service, **kwargs)
        self.theme_manager = theme_manager
        self.limit = limit
        self._jobs: List[TaskJob] = []

    def compose(self) -> ComposeResult:
        t = get_global_i18n().t
        yield Header()
        with Container(id="task-center-body"):
            yield Static(t("task_center.title"), id="task-center-title")
            yield Static(t("task_center.description"), id="task-center-description")
            yield DataTable(id="task-center-table", cursor_type="row")
            yield TaskProgressPanel(id="task-center-panel")
            with Horizontal(id="task-center-actions"):
                yield Button(t("task_center.refresh"), id="task-center-refresh", variant="primary")
                yield Button(t("task_center.back"), id="task-center-back")
        yield Footer()

    def on_mount(self) -> None:
        super().on_mount()
        panel = self.query_one("#task-center-panel", TaskProgressPanel)
        panel.task_service = self.task_service
        self._refresh_table()

    def on_unmount(self) -> None:
        super().on_unmount()

    # ---------------------------------------------------------------- 展示

    @staticmethod
    def _time_label(value: str) -> str:
        return (value or "")[:19].replace("T", " ")

    @staticmethod
    def _status_label(status: Any) -> str:
        t = get_global_i18n().t
        raw = getattr(status, "value", status)
        key = f"task_center.status.{raw}"
        label = t(key)
        return raw if label == key else label

    def _refresh_table(self) -> None:
        t = get_global_i18n().t
        table = self.query_one("#task-center-table", DataTable)
        previous = self._selected_job() if self._jobs else None
        selected_id = previous.id if previous is not None else None

        self._jobs = list(self.task_service.list())
        table.clear(columns=True)
        table.add_columns(
            t("task_center.col_id"),
            t("task_center.col_kind"),
            t("task_center.col_status"),
            t("task_center.col_progress"),
            t("task_center.col_message"),
            t("task_center.col_created_at"),
            t("task_center.col_retry_count"),
        )
        for job in self._jobs:
            table.add_row(
                job.id,
                job.kind,
                self._status_label(job.status),
                f"{max(0, min(100, int(job.progress * 100)))}%",
                job.message or "-",
                self._time_label(job.created_at),
                str(job.retry_count),
                key=job.id,
            )
        if selected_id is not None:
            for index, job in enumerate(self._jobs):
                if job.id == selected_id:
                    table.cursor_coordinate = Coordinate(index, 0)
                    break
        elif self._jobs:
            table.cursor_coordinate = Coordinate(0, 0)
        self._bind_selected()

    def _selected_job(self) -> Optional[TaskJob]:
        table = self.query_one("#task-center-table", DataTable)
        row = table.cursor_row
        if row is None or row < 0 or row >= len(self._jobs):
            row = 0 if self._jobs else -1
        return self._jobs[row] if row >= 0 else None

    def _bind_selected(self) -> None:
        panel = self.query_one("#task-center-panel", TaskProgressPanel)
        job = self._selected_job()
        if job is None:
            panel.display = False
            return
        panel.task_service = self.task_service
        panel.bind_task(job.id)

    def _apply_task_update(self, job: TaskJob) -> None:
        super()._apply_task_update(job)
        self._refresh_table()

    # ---------------------------------------------------------------- 操作

    def _run_action(self, action: str) -> None:
        t = get_global_i18n().t
        job = self._selected_job()
        if job is None:
            self.notify(t("task_center.no_selection"), severity="warning")
            return
        try:
            changed = getattr(self.task_service, action)(job.id)
        except Exception as exc:
            self.notify(t("task_center.action_failed", error=str(exc)), severity="error")
            return
        if changed is None:
            if action == "retry":
                self.notify(t("task_center.retry_not_allowed"), severity="warning")
            else:
                self.notify(t("task_center.action_failed", error=job.id), severity="warning")
        else:
            self.notify(t(f"task_center.{action}_done"), severity="information")
            self._bind_selected()
        self._refresh_table()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        handlers = {
            "task-center-refresh": self._refresh_table,
            "task-center-back": self.action_close_center,
        }
        handler = handlers.get(event.button.id or "")
        if handler is not None:
            handler()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self._bind_selected()

    def on_task_action(self, event: TaskAction) -> None:
        """进度面板自身也调用 service；这里只补一次列表刷新。"""
        if event.task_id is not None:
            self._refresh_table()

    # ---------------------------------------------------------------- 快捷键 / 动作

    def action_refresh_tasks(self) -> None:
        self._refresh_table()

    def action_pause_selected(self) -> None:
        self._run_action("pause")

    def action_resume_selected(self) -> None:
        self._run_action("resume")

    def action_retry_selected(self) -> None:
        self._run_action("retry")

    def action_cancel_selected(self) -> None:
        self._run_action("cancel")

    def action_close_center(self) -> None:
        self.app.pop_screen()
