"""操作历史屏幕（N4 / P4.13）。

展示 ``OperationLog`` 中的历史批次，允许对**任意选中批次**执行撤销 / 重做 /
查看详情，不再局限于最近一次操作（U 键只覆盖最近批次，见 P4.14）。
日志通过 ``operation_log`` 注入，未注入时回退应用单例，便于无界面验证。
"""

from __future__ import annotations

import json
from typing import Any, ClassVar, List, Optional

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal
from textual.coordinate import Coordinate
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, DataTable, Footer, Header, Static

from src.locales.i18n_manager import get_global_i18n
from src.themes.theme_manager import ThemeManager
from src.utils.logger import get_logger

logger = get_logger(__name__)


class OperationDetailDialog(ModalScreen[None]):
    """只读批次详情弹窗；与列表同文件，避免为一个视图新建模块。"""

    CSS = """
    OperationDetailDialog { align: center middle; }
    #operation-detail-panel {
        width: 82%; height: 82%;
        border: round $accent;
        background: $surface;
        padding: 1 2;
    }
    #operation-detail-title { text-style: bold; height: auto; padding-bottom: 1; }
    #operation-detail-body { height: 1fr; overflow-y: auto; }
    """

    BINDINGS: ClassVar[list] = [
        Binding("escape", "close_detail", get_global_i18n().t("common.back")),
    ]

    def __init__(self, record: Any, **kwargs: Any):
        super().__init__(**kwargs)
        self._record = record

    def compose(self) -> ComposeResult:
        t = get_global_i18n().t
        rec = self._record
        lines = [
            f"{t('operation_history.detail_id')}: {rec.operation_id}",
            f"{t('operation_history.detail_type')}: {rec.operation_type}",
            f"{t('operation_history.detail_status')}: {rec.status.value}",
            f"{t('operation_history.detail_created_at')}: {rec.created_at}",
            f"{t('operation_history.detail_finished_at')}: {rec.finished_at or '-'}",
            f"{t('operation_history.detail_undone_at')}: {rec.undone_at or '-'}",
            f"{t('operation_history.detail_counts')}: {rec.target_count} / {rec.success_count} / {rec.fail_count}",
            "",
            f"{t('operation_history.detail_extra')}:",
            json.dumps(rec.extra_obj, ensure_ascii=False, indent=2, default=str),
        ]
        with Container(id="operation-detail-panel"):
            yield Static(t("operation_history.detail_title"), id="operation-detail-title")
            yield Static("\n".join(lines), id="operation-detail-body")
            yield Button(t("common.back"), id="operation-detail-close", variant="primary")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "operation-detail-close":
            self.dismiss(None)

    def action_close_detail(self) -> None:
        self.dismiss(None)


class OperationHistoryScreen(Screen[None]):
    """操作历史列表：类型 / 时间 / 成功数 / 失败数 / 状态 + 撤销、重做、详情。"""

    CSS = """
    OperationHistoryScreen { layout: vertical; }
    #operation-history-body { height: 1fr; padding: 1 2; }
    #operation-history-title { text-style: bold; height: auto; }
    #operation-history-hint { height: auto; color: $text-muted; padding-bottom: 1; }
    #operation-history-table { height: 1fr; }
    #operation-history-actions { height: auto; padding-top: 1; }
    #operation-history-actions Button { margin-right: 1; }
    """

    BINDINGS: ClassVar[list] = [
        Binding("r", "refresh_history", get_global_i18n().t("common.refresh")),
        Binding("u", "undo_selected", get_global_i18n().t("operation_history.undo")),
        Binding("e", "redo_selected", get_global_i18n().t("operation_history.redo")),
        Binding("escape", "close_history", get_global_i18n().t("common.back")),
    ]

    def __init__(
        self,
        theme_manager: Optional[ThemeManager] = None,
        *,
        operation_log: Any = None,
        bookshelf: Any = None,
        limit: int = 50,
        **kwargs: Any,
    ):
        super().__init__(**kwargs)
        self.theme_manager = theme_manager
        self._operation_log = operation_log
        self.bookshelf = bookshelf
        self.limit = limit
        self._records: List[Any] = []

    @property
    def operation_log(self) -> Any:
        """P4.13：批次日志 DI 入口；未注入时回退应用单例。"""
        if self._operation_log is None:
            from src.core.operation_log import OperationLog

            self._operation_log = OperationLog.get_instance()
        return self._operation_log

    @operation_log.setter
    def operation_log(self, value: Any) -> None:
        self._operation_log = value

    def compose(self) -> ComposeResult:
        t = get_global_i18n().t
        yield Header()
        with Container(id="operation-history-body"):
            yield Static(t("operation_history.title"), id="operation-history-title")
            yield Static(t("operation_history.description"), id="operation-history-hint")
            yield DataTable(id="operation-history-table", cursor_type="row")
            with Horizontal(id="operation-history-actions"):
                yield Button(t("operation_history.undo"), id="operation-history-undo", variant="warning")
                yield Button(t("operation_history.redo"), id="operation-history-redo", variant="primary")
                yield Button(t("operation_history.detail"), id="operation-history-detail")
                yield Button(t("common.refresh"), id="operation-history-refresh")
                yield Button(t("common.back"), id="operation-history-back")
        yield Footer()

    def on_mount(self) -> None:
        self._refresh_table()

    # ---------------------------------------------------------------- 展示

    @staticmethod
    def _type_label(operation_type: str) -> str:
        try:
            from src.core.recycle_bin import operation_label

            return operation_label(operation_type)
        except Exception:  # pragma: no cover - 展示层容错
            return operation_type

    @staticmethod
    def _time_label(value: str) -> str:
        return (value or "")[:19].replace("T", " ")

    @staticmethod
    def _status_label(status: Any) -> str:
        t = get_global_i18n().t
        raw = getattr(status, "value", status)
        key = f"operation_history.status.{raw}"
        label = t(key)
        return raw if label == key else label

    def _refresh_table(self) -> None:
        t = get_global_i18n().t
        table = self.query_one("#operation-history-table", DataTable)
        # 撤销 / 重做后表格会重建，保留原选中批次，避免下一击落到首行
        previous = self._selected_record() if self._records else None
        selected_id = previous.operation_id if previous is not None else None
        self._records = list(self.operation_log.list(self.limit))
        table.clear(columns=True)
        table.add_columns(
            t("operation_history.col_type"),
            t("operation_history.col_time"),
            t("operation_history.col_success"),
            t("operation_history.col_fail"),
            t("operation_history.col_status"),
        )
        for rec in self._records:
            table.add_row(
                self._type_label(rec.operation_type),
                self._time_label(rec.created_at),
                str(rec.success_count),
                str(rec.fail_count),
                self._status_label(rec.status),
                key=rec.operation_id,
            )
        if selected_id is not None:
            for index, rec in enumerate(self._records):
                if rec.operation_id == selected_id:
                    table.cursor_coordinate = Coordinate(index, 0)
                    break

    def _selected_record(self) -> Optional[Any]:
        table = self.query_one("#operation-history-table", DataTable)
        row = table.cursor_row
        if row is None or row < 0 or row >= len(self._records):
            return None
        return self._records[row]

    # ---------------------------------------------------------------- 操作

    def _reload_bookshelf(self) -> None:
        if self.bookshelf is not None:
            try:
                self.bookshelf._load_books()
            except Exception as exc:
                logger.error(f"操作历史刷新书架失败: {exc}")
        try:
            from src.ui.messages import RefreshBookshelfMessage

            self.app.post_message(RefreshBookshelfMessage())
        except Exception:
            pass

    def _undo_selected(self) -> None:
        t = get_global_i18n().t
        rec = self._selected_record()
        if rec is None:
            self.notify(t("operation_history.no_selection"), severity="warning")
            return
        try:
            report = self.operation_log.undo(rec.operation_id)
        except Exception as exc:
            logger.error(f"撤销批次 {rec.operation_id} 失败: {exc}")
            self.notify(t("operation_history.action_failed", error=str(exc)), severity="error")
            return
        if report.get("status") in ("not_found", "already_undone"):
            self.notify(t("operation_history.action_failed", error=report.get("reason", "")),
                        severity="warning")
        else:
            self.notify(t("operation_history.undo_done", count=(report.get("db") or {}).get("ok", 0)),
                        severity="information")
            self._reload_bookshelf()
        self._refresh_table()

    def _redo_selected(self) -> None:
        t = get_global_i18n().t
        rec = self._selected_record()
        if rec is None:
            self.notify(t("operation_history.no_selection"), severity="warning")
            return
        try:
            report = self.operation_log.redo(rec.operation_id)
        except Exception as exc:
            logger.error(f"重做批次 {rec.operation_id} 失败: {exc}")
            self.notify(t("operation_history.action_failed", error=str(exc)), severity="error")
            return
        if report.get("status") in ("not_found", "not_undone", "unavailable"):
            self.notify(t("operation_history.action_failed", error=report.get("reason", "")),
                        severity="warning")
        else:
            self.notify(t("operation_history.redo_done"), severity="information")
            self._reload_bookshelf()
        self._refresh_table()

    def _show_detail(self) -> None:
        t = get_global_i18n().t
        rec = self._selected_record()
        if rec is None:
            self.notify(t("operation_history.no_selection"), severity="warning")
            return
        self.app.push_screen(OperationDetailDialog(rec))

    # ---------------------------------------------------------------- 事件

    def on_button_pressed(self, event: Button.Pressed) -> None:
        handlers = {
            "operation-history-undo": self._undo_selected,
            "operation-history-redo": self._redo_selected,
            "operation-history-detail": self._show_detail,
            "operation-history-refresh": self._refresh_table,
            "operation-history-back": self.action_close_history,
        }
        handler = handlers.get(event.button.id)
        if handler is not None:
            handler()

    def action_refresh_history(self) -> None:
        self._refresh_table()

    def action_undo_selected(self) -> None:
        self._undo_selected()

    def action_redo_selected(self) -> None:
        self._redo_selected()

    def action_close_history(self) -> None:
        self.app.pop_screen()
