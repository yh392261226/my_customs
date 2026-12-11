"""书库健康面板（N5 / P5.15）。

统计逻辑全部下沉到 ``src.core.library_health`` 的纯函数，这里只做展示与
「点击类别 → 把对应书籍路径交回书架页筛选」的跳转。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.widgets import Button, DataTable, Footer, Header, Label

from src.core.library_health import (
    LibraryHealthReport,
    collect_library_health,
    recycle_bin_usage,
)
from src.core.recycle_bin import get_recycle_bin
from src.locales.i18n_manager import get_global_i18n
from src.utils.file_utils import FileUtils
from src.utils.logger import get_logger

logger = get_logger(__name__)


class LibraryHealthScreen(Screen[Optional[Dict[str, Any]]]):
    """展示七类健康问题；点击类别 dismiss 并返回 ``(key, paths)`` 供书架筛选。"""

    DEFAULT_CSS = """
    LibraryHealthScreen { align: center top; }
    LibraryHealthScreen > Vertical {
        width: 100%; height: 1fr; padding: 1;
    }
    LibraryHealthScreen #health-table { height: 1fr; min-height: 10; }
    LibraryHealthScreen #health-status { height: auto; }
    LibraryHealthScreen Button { width: auto; }
    """

    BINDINGS = [("escape", "back", "返回")]

    def __init__(self, bookshelf: Any, db_manager: Any) -> None:
        super().__init__()
        self.bookshelf = bookshelf
        self.db_manager = db_manager
        self.report: Optional[LibraryHealthReport] = None

    def compose(self) -> ComposeResult:
        t = get_global_i18n().t
        yield Header()
        with Vertical(id="health-window"):
            yield Label(t("library_health.title"), id="health-title")
            yield Label(t("library_health.subtitle"), id="health-subtitle")
            yield DataTable(id="health-table", zebra_stripes=True)
            yield Label("", id="health-status")
            with Horizontal(id="health-actions"):
                yield Button(t("library_health.jump"), id="health-jump", variant="primary")
                yield Button(t("library_health.refresh"), id="health-refresh")
                yield Button(t("library_health.back"), id="health-back")
        yield Footer()

    @property
    def _table(self) -> DataTable:
        return self.query_one("#health-table", DataTable)

    def _books(self):
        """优先用书架内存对象（保留缺文件标记），失败时退回 DB。"""
        try:
            books = self.bookshelf.get_all_books()
            if books:
                return books
        except Exception as exc:
            logger.debug(f"从书架取书籍失败，回退 DB: {exc}")
        try:
            return self.db_manager.get_all_books()
        except Exception as exc:
            logger.warning(f"读取书库失败: {exc}")
            return []

    def _reload(self) -> None:
        t = get_global_i18n().t
        try:
            stats = recycle_bin_usage(get_recycle_bin(self.db_manager))
        except Exception as exc:
            logger.debug(f"统计回收站占用失败: {exc}")
            stats = {"count": 0, "bytes": 0}
        self.report = collect_library_health(self._books(), recycle_bin_stats=stats)
        table = self._table
        table.clear(columns=True)
        table.add_columns(
            t("library_health.col_category"),
            t("library_health.col_count"),
            t("library_health.col_bytes"),
        )
        for finding in self.report.findings:
            label = t(f"library_health.cat_{finding.key}")
            size_text = (
                FileUtils.format_file_size(finding.total_bytes)
                if finding.total_bytes else "-"
            )
            table.add_row(label, str(finding.count), size_text, key=finding.key)
        self.query_one("#health-status", Label).update(
            t("library_health.status", books=self.report.total_books,
              size=FileUtils.format_file_size(self.report.total_bytes))
        )

    def on_mount(self) -> None:
        self._reload()

    def _finding_at(self, row: int):
        if self.report is None or row < 0 or row >= len(self.report.findings):
            return None
        return self.report.findings[row]

    def _jump(self, row: Optional[int]) -> None:
        if row is None:
            self.query_one("#health-status", Label).update(
                get_global_i18n().t("library_health.no_selection")
            )
            return
        finding = self._finding_at(row)
        if finding is None or not finding.jumpable:
            self.query_one("#health-status", Label).update(
                get_global_i18n().t("library_health.no_jump")
            )
            return
        self.dismiss({"key": finding.key, "paths": tuple(finding.paths)})

    @staticmethod
    def _row_from_event(event: Any) -> Optional[int]:
        coordinate = getattr(event, "coordinate", None)
        return getattr(coordinate, "row", None)

    def on_data_table_cell_selected(self, event: DataTable.CellSelected) -> None:
        """点击条目即跳到书架筛选结果。"""
        self._jump(self._row_from_event(event))

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self._jump(self._row_from_event(event))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "health-refresh":
            self._reload()
        elif event.button.id == "health-jump":
            table = self._table
            self._jump(getattr(getattr(table, "cursor_coordinate", None), "row", None))
        elif event.button.id == "health-back":
            self.dismiss(None)

    def action_back(self) -> None:
        self.dismiss(None)
