"""服务端分页表格控制器 + 视图（N2 / P2.22）。

复用既有 ``PagingDataTable``（边界翻页）、``TTLLRUCache`` + ``make_cache_key``
（页缓存）、``BookSelectionModel``（跨页选择）与 ``FilterBar``（筛选），
不重写正文分页 ``PaginationCalculator``。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional, Protocol, Sequence, Tuple

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, DataTable, Label

from src.ui.components.paging_data_table import PagingDataTable
from src.ui.models.book_selection import BookSelectionModel
from src.ui.widgets.filter_bar import FilterBar, FiltersChanged
from src.ui.widgets.status_badge import StatusBadge
from src.utils.cache_utils import TTLLRUCache, make_cache_key


@dataclass(frozen=True)
class PageResult:
    items: Tuple[Any, ...]
    total: int
    offset: int = 0
    limit: int = 50


class PagedDataSource(Protocol):
    def fetch(
        self,
        offset: int,
        limit: int,
        filters: Dict[str, str],
        sort: str,
    ) -> PageResult: ...


class AsyncPagedTableController:
    """与 UI 无关的分页状态机：页码、筛选、排序、缓存、选中。"""

    def __init__(
        self,
        data_source: PagedDataSource,
        *,
        page_size: int = 50,
        cache: Optional[TTLLRUCache] = None,
    ):
        self.data_source = data_source
        self.page_size = max(1, int(page_size))
        # 必须用 is not None：TTLLRUCache 定义了 __len__，空缓存为 falsy，
        # 用 `cache or ...` 会丢掉外部注入的共享缓存，令失效操作无效。
        self.cache = (
            cache if cache is not None else TTLLRUCache(max_size=32, ttl_seconds=120.0)
        )
        self.selection = BookSelectionModel()
        self.filters: Dict[str, str] = {}
        self.sort = ""
        self.page = 1
        self.total = 0
        self.loading = False

    @property
    def total_pages(self) -> int:
        return max(1, (self.total + self.page_size - 1) // self.page_size)

    def set_filters(self, filters: Dict[str, str]) -> None:
        self.filters = dict(filters)
        self.page = 1
        self.cache.clear()

    def set_sort(self, sort: str) -> None:
        self.sort = sort
        self.page = 1
        self.cache.clear()

    def load(self, page: Optional[int] = None) -> PageResult:
        target = self.page if page is None else max(1, page)
        key = make_cache_key(
            "page", self.filters, self.sort, target, self.page_size
        )
        cached = self.cache.get(key)
        if cached is not None:
            self.page, self.total = target, cached.total
            return cached
        self.loading = True
        try:
            result = self.data_source.fetch(
                (target - 1) * self.page_size,
                self.page_size,
                dict(self.filters),
                self.sort,
            )
        finally:
            self.loading = False
        self.cache.set(key, result)
        self.page, self.total = target, result.total
        return result

    def next_page(self) -> PageResult:
        return self.load(min(self.page + 1, self.total_pages))

    def prev_page(self) -> PageResult:
        return self.load(max(self.page - 1, 1))


class AsyncPagedTable(Vertical):
    """视图：组合 FilterBar、PagingDataTable 与状态徽标。"""

    DEFAULT_CSS = """
    AsyncPagedTable { height: 1fr; }
    AsyncPagedTable PagingDataTable { height: 1fr; }
    """

    def __init__(
        self,
        data_source: PagedDataSource,
        fields: Sequence[Any] = ("keyword",),
        *,
        page_size: int = 50,
        columns: Sequence[str] = ("项目",),
        **kwargs: Any,
    ):
        super().__init__(**kwargs)
        self.controller = AsyncPagedTableController(data_source, page_size=page_size)
        self.fields = tuple(fields)
        self.columns = tuple(columns)

    @property
    def _current_page(self) -> int:
        return self.controller.page

    @property
    def _total_pages(self) -> int:
        return self.controller.total_pages

    @property
    def page_size(self) -> int:
        """供 ``PagingDataTable`` 的边界翻页判定读取。"""
        return self.controller.page_size

    def compose(self) -> ComposeResult:
        yield FilterBar(self.fields, id="paged-filter")
        yield StatusBadge("pending", id="paged-status")
        yield PagingDataTable(id="paged-table", zebra_stripes=True)
        with Horizontal(id="paged-nav"):
            yield Button("上一页", id="paged-prev")
            yield Label("第 1 页", id="paged-page-label")
            yield Button("下一页", id="paged-next")

    def on_mount(self) -> None:
        table = self.query_one("#paged-table", PagingDataTable)
        table.clear(columns=True)
        for column in self.columns:
            table.add_column(column, key=column)
        self.refresh_page()

    def refresh_page(self) -> PageResult:
        result = self.controller.load()
        table = self.query_one("#paged-table", DataTable)
        table.clear()
        for item in result.items:
            values = item if isinstance(item, (tuple, list)) else (item,)
            table.add_row(*[str(value) for value in values])
        self.query_one("#paged-page-label", Label).update(
            f"第 {self.controller.page}/{self.controller.total_pages} 页 · 共 {result.total} 条"
        )
        self.query_one("#paged-status", StatusBadge).set_status("succeeded")
        return result

    def _go_to_next_page(self) -> None:
        self.controller.next_page()
        self.refresh_page()

    def _go_to_prev_page(self) -> None:
        self.controller.prev_page()
        self.refresh_page()

    def on_filters_changed(self, message: FiltersChanged) -> None:
        self.controller.set_filters(message.filters)
        self.refresh_page()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "paged-next":
            self._go_to_next_page()
        elif event.button.id == "paged-prev":
            self._go_to_prev_page()
