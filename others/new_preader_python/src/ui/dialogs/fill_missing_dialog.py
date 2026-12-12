"""
补足缺失章节弹窗 —— 两阶段模式：爬取 → 分组合并确认
阶段1：爬取新书籍内容
阶段2：多选书籍 + 分配到前/中/后三组 + 独立位置控制 + 预览搜索 + 执行合并
"""

import os
from datetime import datetime
from typing import Dict, Any, Optional, ClassVar, List, Set

from textual.screen import ModalScreen
from textual.app import ComposeResult
from textual.containers import Container, Horizontal, Vertical, VerticalScroll
from textual.widgets import (
    Header, Footer, Button, Label, Input, Select,
    Static, DataTable,
)
from textual import on
from textual import events

from src.locales.i18n_manager import get_global_i18n
from src.utils.logger import get_logger
from src.utils.visual_merge_helper import VisualMergeHelper
from src.ui.utils.smart_title_utils import SmartTitleUtils
from src.utils.book_typeset import typeset_body, split_chapters
from src.core.operation_log import OperationLog
from src.ui.dialogs.operation_preview_dialog import OperationPreviewDialog, PreviewItem

logger = get_logger(__name__)


class FillMissingDialog(ModalScreen[Dict[str, Any]]):
    """可复用的补足缺失章节弹窗 - 支持多文件分组分配合并"""

    CSS_PATH = "../styles/fill_missing_dialog.tcss"

    BINDINGS: ClassVar[list[tuple[str, str, str]]] = [
        ("escape", "cancel", get_global_i18n().t('common.close')),
        ("s", "toggle_crawl", get_global_i18n().t('crawler.toggle_crawl')),
        ("e", "toggle_monitor", get_global_i18n().t('common.start_listen')),
        ("/", "search_preview", get_global_i18n().t('fill_missing.search_key')),
        ("a", "toggle_select_all", get_global_i18n().t('fill_missing.toggle_select_shortcut')),
        ("p", "move_up", get_global_i18n().t('common.move_up')),
        ("n", "move_down", get_global_i18n().t('common.move_down')),
        ("space", "toggle_row", get_global_i18n().t('fill_missing.toggle_row_shortcut')),
        # v：预览左侧「新爬取的书籍」当前光标所在行；可视化合并让位给大写 V
        ("v", "preview_current_book", get_global_i18n().t('common.preview_book')),
        ("V", "visual_merge", get_global_i18n().t('fill_missing.visual_merge_btn')),
        ("S", "search_chapters", get_global_i18n().t('common.search_chapter')),
        ("y", "copy_title", get_global_i18n().t('fill_missing.copy_title_shortcut')),
    ]

    # 预览最大行数（避免超大文件导致性能问题）
    PREVIEW_MAX_LINES: int = 500
    PREVIEW_CONTEXT_LINES: int = 5

    # 预览区内容列的基础宽度（会根据终端宽度动态调整）
    PREVIEW_CONTENT_BASE_WIDTH: int = 100

    # 分组键
    GROUP_FRONT = "front"
    GROUP_MIDDLE = "middle"
    GROUP_BACK = "back"

    def __init__(
        self,
        theme_manager,
        novel_site: Dict[str, Any],
        target_book: Optional[Dict[str, Any]] = None,
        db_manager=None,
        parser_override: Optional[str] = None,
        operation_log: Optional[OperationLog] = None,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.theme_manager = theme_manager
        self.i18n = get_global_i18n()
        self.novel_site = novel_site or {}
        self.target_book = target_book or {}
        self.db_manager = db_manager
        # P4.9：批次状态唯一入口，允许注入以便无界面验证（A3/A4）
        self.operation_log = operation_log
        self._last_operation_id: Optional[str] = None
        # 当前爬取使用的解析器（来自主界面用户选择，None 时由站点默认决定）
        self.parser_override = parser_override

        self._stage: str = "crawl"

        # 爬取状态
        self.is_crawling: bool = False
        self.current_task_id: Optional[str] = None
        self.selected_browser: str = "chrome"
        self.selected_window_index: Optional[int] = None
        self._refreshing_windows: bool = False  # 刷新窗口列表时，屏蔽程序化修改下拉框值误触发的选择事件
        self.window_options: List[Dict[str, Any]] = []
        self.browser_monitor = None
        self.browser_monitor_active: bool = False
        self._crawler_manager = None
        self._crawling_novel_ids: List[str] = []

        # 合并状态 - 多分组
        self._crawled_books: List[Dict[str, Any]] = []
        self._selected_indices: Set[str] = set()  # 当前选中的书籍 novel_id 集合（基于身份，排序/移动自动跟随）

        # 列标题排序相关状态（点击表头排序，参考合并详情弹窗）
        self._sort_column: Optional[str] = None  # 当前排序列 key: selected / title / group
        self._sort_reverse: bool = False  # False=升序, True=降序
        # 三个插入组: {group_key -> {"books": [novel_id 列表], "line": Optional[int]}}
        self._insert_groups: Dict[str, Dict[str, Any]] = {
            self.GROUP_FRONT: {"books": [], "line": None},
            self.GROUP_MIDDLE: {"books": [], "line": None},
            self.GROUP_BACK: {"books": [], "line": None},
        }
        self._target_lines: List[str] = []  # 目标文件按行分割的内容

        # ── 搜索导航状态 ──
        self._search_matches: List[int] = []  # 匹配的行号列表
        self._search_current_match: int = -1  # 当前显示的匹配索引（0-based，-1=无）
        self._current_search_keyword: str = ""  # 当前的搜索关键词

        # 等待模式：点击"开始爬取"时输入框为空，则保持等待状态，
        # 等待浏览器监听自动填入书籍ID后自动开始爬取（与爬取管理页面一致）
        self._waiting_for_id: bool = False
        self._waiting_timer = None  # 等待模式下的防抖定时器

    # ─── Compose ────────────────────────────────────────────

    def compose(self) -> ComposeResult:
        title = self.target_book.get('novel_title', '') or ''
        novel_id = str(self.target_book.get('novel_id', '')) or ''
        status = self.target_book.get('status', '') or ''
        book_info = f"{title}  |  ID: {novel_id}  |  {status}"

        yield Container(
            Vertical(
                Label(f"  {self.i18n.t('fill_missing.title')}  ", id="fm-title"),
                Static(book_info, id="fm-book-info"),

                # ═══ 顶部：爬取操作行（始终可见，可继续爬取）═══
                Horizontal(
                    *([Button(self.i18n.t('common.select_book'), id="fm-choose-books-btn")]
                      if self.novel_site.get("selectable_enabled", True) else []),
                    Input(placeholder=self.i18n.t('crawler.novel_id_placeholder_multi'), id="fm-novel-id-input"),
                    Button(self.i18n.t('crawler.start_crawl'), id="fm-toggle-crawl-btn", variant="primary"),
                    Button(self.i18n.t('common.copy_id'), id="fm-copy-ids-btn"),
                    Button(self.i18n.t('common.start_listen'), id="fm-toggle-monitor-btn", variant="success"),
                    Select(id="fm-browser-select",
                        options=[(self.i18n.t('common.browser'), "chrome"), ("Chrome", "chrome"), ("Safari", "safari"), ("Brave", "brave")],
                        value="chrome",
                    ),
                    Select(id="fm-window-select", options=[(self.i18n.t('crawler.all_windows'), "all")], value="all"),
                    Button(self.i18n.t('crawler.refresh_windows'), id="fm-refresh-window-btn"),
                    id="fm-fill-row",
                ),

                # ═══ 中部：左右分栏（书籍选择 | 分组结果）═══
                Horizontal(
                    # 左侧：新爬取书籍 DataTable + 操作按钮
                    Vertical(
                        Label(self.i18n.t('fill_missing.new_books_label'), id="fm-new-books-label"),
                        DataTable(id="fm-books-table"),
                        # 选择+分配按钮行
                        Horizontal(
                            Button(self.i18n.t('common.preview'), id="fm-preview-book-btn", variant="primary"),
                            Button(self.i18n.t('common.select_all'), id="fm-select-all-btn", variant="default"),
                            Button(self.i18n.t('common.move_up'), id="fm-move-up-btn", variant="default"),
                            Button(self.i18n.t('common.move_down'), id="fm-move-down-btn", variant="default"),
                            Label(self.i18n.t('fill_missing.move_to_pos'), id="fm-pos-label"),
                            Input(
                                placeholder=self.i18n.t('common.line_no'),
                                id="fm-move-to-pos-input",
                                type="integer",
                            ),
                            Button(self.i18n.t('fill_missing.move_to_pos_btn'), id="fm-move-to-pos-btn", variant="primary"),
                            Button(self.i18n.t('fill_missing.assign_front'), id="fm-assign-front-btn", variant="success"),
                            Button(self.i18n.t('fill_missing.assign_middle'), id="fm-assign-middle-btn", variant="warning"),
                            Button(self.i18n.t('fill_missing.assign_back'), id="fm-assign-back-btn", variant="primary"),
                            id="fm-sel-ops-row",
                        ),
                        id="fm-left-panel",
                    ),

                    # 右侧：分组显示 + 行号输入
                    Vertical(
                        Label(self.i18n.t('fill_missing.group_plan'), id="fm-group-plan-label"),
                        VerticalScroll(
                            Static("", id="fm-group-display", classes="group-display"),
                            id="fm-group-scroll",
                        ),
                        # 分组清空按钮（清空后书籍会重新勾选到左侧，可重新排序再分配覆盖）
                        Button(self.i18n.t('fill_missing.clear_groups'), id="fm-clear-groups-btn", variant="error"),
                        # 中间组的行号输入 + 快速定位
                        Horizontal(
                            Label(f"{self.i18n.t('fill_missing.middle_line')}:", classes="label-text"),
                            Input(placeholder=self.i18n.t('fill_missing.line_placeholder'), id="fm-middle-line-input"),
                            Button(self.i18n.t('fill_missing.preview_btn'), id="fm-middle-preview-btn"),
                            Select(
                                id="fm-quick-pos-select",
                                options=[
                                    (self.i18n.t('fill_missing.quick_pos_hint'), ""),
                                    (self.i18n.t('common.start'), "beginning"),
                                    (self.i18n.t('fill_missing.quick_pos_middle'), "middle"),
                                    (self.i18n.t('common.end'), "end"),
                                ],
                                value="",
                            ),
                            id="fm-middle-line-row",
                        ),
                        id="fm-right-top-panel",
                    ),
                    id="fm-main-split",
                ),

                # 搜索+预览区（含导航按钮）
                Horizontal(
                    Input(placeholder=self.i18n.t('fill_missing.search_placeholder'), id="fm-search-input"),
                    Button(self.i18n.t('common.search'), id="fm-search-btn"),
                    Button("◀", id="fm-search-prev-btn", variant="default"),
                    Label("", id="fm-search-match-label", classes="label-text"),
                    Button("▶", id="fm-search-next-btn", variant="default"),
                    Button(self.i18n.t('fill_missing.set_as_insert_pos'), id="fm-set-insert-pos-btn", variant="warning"),
                    Button(self.i18n.t('fill_missing.load_preview_btn'), id="fm-load-preview-btn"),
                    Button(self.i18n.t('fill_missing.visual_merge_btn'), id="fm-visual-merge-btn", variant="success"),
                    Button(self.i18n.t('common.search_chapter'), id="fm-search-chapters-btn", variant="warning"),
                    id="fm-search-row",
                ),
                # 预览区（DataTable，支持点击行号设为插入位置）
                DataTable(id="fm-preview-content"),

                # 底部：新书名 + 合并按钮 + 取消
                Horizontal(
                    Label(self.i18n.t('fill_missing.new_name') + ": ", classes="label-text"),
                    Input(id="fm-new-name-input", value=title),
                    Button(self.i18n.t('merge_detail.smart_title'), id="fm-smart-title-btn", variant="success"),
                    Button(self.i18n.t('fill_missing.clear_title'), id="fm-clear-title-btn", variant="warning"),
                    Button(self.i18n.t('fill_missing.confirm_merge'), id="fm-confirm-btn", variant="primary"),
                    Button(self.i18n.t('common.cancel'), id="fm-cancel-btn", variant="error"),
                    id="fm-rename-row",
                ),

                Label("", id="fm-status"),

                Horizontal(
                    id="fm-buttons",
                ),
                id="fm-container",
            )
        )
        yield Footer()

    # ─── Mount ──────────────────────────────────────────────

    def on_mount(self) -> None:
        self.theme_manager.apply_theme_to_screen(self)
        try:
            input_widget = self.query_one("#fm-novel-id-input", Input)
            input_widget.focus()
        except Exception:
            pass

    # ─── 阶段切换 ──────────────────────────────────────────

    def _switch_to_merge_stage(self) -> None:
        """进入合并模式：填充数据并初始化显示（单屏模式，无需切换面板）"""
        try:
            self._stage = "merge"
            logger.info("进入合并模式")
            self._populate_merge_data()
            # 自动加载目标文件预览
            self._load_target_preview()

            # 进入合并模式后将焦点移到书籍列表 DataTable，
            # 否则焦点仍停留在输入框（on_mount 时聚焦的 #fm-novel-id-input），
            # 此时按 a / space 会被输入框当作文本输入消费，导致全局快捷键失效。
            try:
                self.query_one("#fm-books-table", DataTable).focus()
            except Exception:
                pass

        except Exception as e:
            logger.error(f"进入合并模式失败: {e}")

    def _switch_to_crawl_stage(self) -> None:
        """返回爬取模式（单屏模式下仅重置状态）"""
        self._stage = "crawl"
        self._update_status_text(self.i18n.t('fill_missing.returned_to_crawl'))

    # ─── 数据填充与显示更新 ───────────────────────────────

    def _populate_merge_data(self) -> None:
        """填充合并预览数据"""
        try:
            # 目标书籍摘要 — 更新到状态栏（单屏模式不再有独立区域）
            t_title = self.target_book.get('novel_title', '') or ''
            t_file = self.target_book.get('file_path', '') or ''
            has_content = os.path.exists(t_file) and os.path.getsize(t_file) > 0 if t_file else False
            summary = f"{self.i18n.t('fill_missing.target')}: {t_title}"
            if has_content:
                size_kb = os.path.getsize(t_file) / 1024
                total_lines = sum(1 for _ in open(t_file, 'r', encoding='utf-8'))
                summary += f"  ({size_kb:.1f} KB / {total_lines} {self.i18n.t('fill_missing.lines')})"
            else:
                summary += f"  ({self.i18n.t('fill_missing.no_file_or_empty')})"
            self._update_status_text(summary)

            # 新爬取的书籍列表（带复选标记）
            self._refresh_books_list_display()

            # 刷新分组显示
            self._refresh_group_display()

            # 默认新书名建议
            name_input = self.query_one("#fm-new-name-input", Input)
            if not name_input.value.strip():
                suggested = self._suggest_merged_name()
                if suggested:
                    name_input.value = suggested
        except Exception as e:
            logger.error(f"填充合并数据失败: {e}")

    def _refresh_books_list_display(self, restore_cursor: bool = True, target_cursor: int = -1) -> None:
        """刷新新爬取书籍列表显示（DataTable），标注选中状态和已分配状态"""
        # 弹窗已卸载（DOM 销毁）时直接跳过，避免 query_one 触发 "No nodes match" 报错
        if not self.is_attached:
            return
        try:
            table = self.query_one("#fm-books-table", DataTable)

            # 保存当前光标位置（或使用指定的目标位置）
            if target_cursor >= 0:
                current_cursor = target_cursor
            else:
                current_cursor = table.cursor_row

            table.clear(columns=True)

            # 定义列（第一列为独立的选择状态列，参考爬取管理页面）
            # 排序列显示方向箭头
            def _col_label(base: str, ck: str) -> str:
                if self._sort_column == ck:
                    return base + (" ▼" if self._sort_reverse else " ▲")
                return base

            table.add_column(_col_label(get_global_i18n().t('common.selected'), "selected"), key="selected", width=5)
            table.add_column("#", key="idx", width=4)
            table.add_column(_col_label(self.i18n.t('fill_missing.col_title'), "title"), key="title", width=60)
            table.add_column(_col_label(self.i18n.t('fill_missing.col_group'), "group"), width=4)

            if not self._crawled_books:
                return

            assigned_nids: Set[str] = set()
            for group_data in self._insert_groups.values():
                assigned_nids.update(group_data["books"])

            for i, book in enumerate(self._crawled_books):
                b_title = book.get('title', book.get('novel_title', ''))
                b_file = book.get('file_path', '')
                exists = os.path.exists(b_file) if b_file else False
                cur_nid = book.get('novel_id')

                # 独立选中列
                is_selected = cur_nid in self._selected_indices
                sel_mark = "✓" if is_selected else ""

                # 分配状态（分组 books 存储 novel_id，排序后位置变化也能正确匹配）
                group_mark = ""
                if cur_nid in assigned_nids:
                    for gkey, gdata in self._insert_groups.items():
                        if cur_nid in gdata["books"]:
                            glabel = {self.GROUP_FRONT: "F", self.GROUP_MIDDLE: "M", self.GROUP_BACK: "B"}.get(gkey, "?")
                            group_mark = f"[{glabel}]"
                            break

                status_tag = "" if exists else " ✗"

                row_key = str(i)
                table.add_row(
                    sel_mark,
                    str(i + 1),
                    f"{b_title}{status_tag}",
                    group_mark,
                    key=row_key,
                )

            # 恢复光标位置（仅当 restore_cursor=True 时）
            if restore_cursor and table.rows:
                # 当前光标可能在 clear 重建后丢失（为 None），回退到首行，
                # 否则后续空格/方向键会因 cursor_row 为 None 而无法定位行。
                if current_cursor is None or not (0 <= current_cursor < len(table.rows)):
                    current_cursor = 0
                # 确保表格重新获得焦点，move_cursor 才能生效（避免焦点落在输入框时
                # cursor_row 为 None，导致空格选中/取消失效）。
                try:
                    table.focus()
                except Exception:
                    pass
                if hasattr(table, 'move_cursor'):
                    table.move_cursor(row=current_cursor)

        except Exception as e:
            # 屏幕可能已卸载导致节点不存在，属正常现象，降级为 debug 避免刷屏
            logger.debug(f"刷新书籍列表显示失败（屏幕可能已卸载）: {e}")

    def _title_by_nid(self, nid: str) -> str:
        """按 novel_id 在当前列表中查找书名（分组存储基于 novel_id，排序/移动后位置变化也能正确找到）"""
        for b in self._crawled_books:
            if b.get('novel_id') == nid:
                return b.get('title', b.get('novel_title', f'#{nid}'))
        return str(nid)

    def _nids_to_indices(self, nids: List[str]) -> List[int]:
        """将分组内部存储的 novel_id 列表转换为当前列表中的位置索引（供可视化合并前端定位）"""
        nid_to_idx = {b.get('novel_id'): i for i, b in enumerate(self._crawled_books)}
        return [nid_to_idx[n] for n in nids if n in nid_to_idx]

    def _refresh_group_display(self) -> None:
        """刷新分组计划显示"""
        # 弹窗已卸载（DOM 销毁）时直接跳过，避免 query_one 触发 "No nodes match" 报错
        if not self.is_attached:
            return
        try:
            display_el = self.query_one("#fm-group-display", Static)
            lines = []
            total_assigned = 0

            # 前置组
            front_books = self._insert_groups[self.GROUP_FRONT]["books"]
            total_assigned += len(front_books)
            if front_books:
                titles = " → ".join([self._title_by_nid(nid) for nid in front_books])
                lines.append(f"  ├─ {self.i18n.t('fill_missing.group_front')}: {titles}")

            # 中间组
            mid_books = self._insert_groups[self.GROUP_MIDDLE]["books"]
            mid_line = self._insert_groups[self.GROUP_MIDDLE]["line"]
            total_assigned += len(mid_books)
            if mid_books:
                titles = " → ".join([self._title_by_nid(nid) for nid in mid_books])
                line_str = f"@{mid_line}" if mid_line is not None else "?"
                lines.append(f"  ├─ {self.i18n.t('fill_missing.group_middle')}({line_str}): {titles}")
                # 同步行号到输入框
                try:
                    line_input = self.query_one("#fm-middle-line-input", Input)
                    if mid_line is not None and line_input.value.strip() != str(mid_line):
                        line_input.value = str(mid_line)
                except Exception:
                    pass

            # 后置组
            back_books = self._insert_groups[self.GROUP_BACK]["books"]
            total_assigned += len(back_books)
            if back_books:
                titles = " → ".join([self._title_by_nid(nid) for nid in back_books])
                lines.append(f"  └─ {self.i18n.t('fill_missing.group_back')}: {titles}")

            unassigned = len(self._crawled_books) - total_assigned
            if not lines:
                lines.append(f"  ({self.i18n.t('fill_missing.no_group_yet')})")
            elif unassigned > 0:
                lines.append(f"\n  {self.i18n.t('fill_missing.unassigned_count').format(count=unassigned)}")

            display_el.update("\n".join(lines))
        except Exception as e:
            # 屏幕可能已卸载导致节点不存在，属正常现象，降级为 debug 避免刷屏
            logger.debug(f"刷新分组显示失败（屏幕可能已卸载）: {e}")

    def _suggest_merged_name(self) -> str:
        try:
            target_title = self.target_book.get('novel_title', '') or ''
            selected_nids = set()
            for gkey in (self.GROUP_FRONT, self.GROUP_MIDDLE, self.GROUP_BACK):
                selected_nids.update(self._insert_groups[gkey]["books"])
            nid_to_title = {
                b.get('novel_id'): b.get('title', b.get('novel_title', '')) or ''
                for b in self._crawled_books
            }
            if selected_nids:
                candidate_titles = [nid_to_title.get(nid, '') for nid in selected_nids]
            else:
                candidate_titles = [t for t in nid_to_title.values()]
            new_titles = [t for t in candidate_titles if t]
            all_titles = new_titles + [target_title]
            import re
            numbers = []
            for t in all_titles:
                match = re.search(r'(\d+)(?:\s*[-\u2013\u2014~]\s*(\d+))?', t)
                if match:
                    start = int(match.group(1))
                    end = int(match.group(2)) if match.group(2) else start
                    numbers.append((start, end))
            if len(numbers) >= 2:
                nums_sorted = sorted(set(n[0] for n in numbers) | set(n[1] for n in numbers))
                prefix = re.split(r'\d', target_title)[0].strip() if target_title else ''
                return f"{prefix}{nums_sorted[0]}-{nums_sorted[-1]}"
            return target_title
        except Exception:
            return self.target_book.get('novel_title', '') or ''

    # ─── 选择操作（全选/反选/分配）────────────────────────

    @on(Button.Pressed, "#fm-select-all-btn")
    def on_select_all_btn(self):
        """全选/取消全选按钮：切换"""
        self._toggle_select_all()

    def action_toggle_select_all(self):
        """快捷键 a: 全选/取消全选切换"""
        if self._stage == "merge":
            self._toggle_select_all()

    def _toggle_select_all(self):
        """内部实现：全选↔取消全选切换（基于 novel_id 身份，排序不影响）"""
        all_nids = {b.get('novel_id') for b in self._crawled_books}
        if self._selected_indices >= all_nids:
            # 已全选 → 取消全选
            self._selected_indices = set()
        else:
            # 未全选 → 全选
            self._selected_indices = set(all_nids)
        self._refresh_books_list_display()
        # 更新按钮文字显示当前状态
        btn = self.query_one("#fm-select-all-btn", Button)
        if self._selected_indices >= all_nids:
            btn.label = self.i18n.t('common.deselect')
        else:
            btn.label = self.i18n.t('common.select_all')

    # ─── 上移/下移排序（按钮 + 快捷键 p/n）───────────────────

    @on(Button.Pressed, "#fm-move-up-btn")
    def on_move_up_btn(self):
        """上移按钮：将当前行书籍上移一位"""
        self.action_move_up()

    @on(Button.Pressed, "#fm-move-down-btn")
    def on_move_down_btn(self):
        """下移按钮：将当前行书籍下移一位"""
        self.action_move_down()

    @on(Button.Pressed, "#fm-move-to-pos-btn")
    def on_move_to_pos_btn(self):
        """移动到指定位置按钮：将当前光标所在书籍移动到输入的行号位置（1-based）"""
        self._move_book_to_input_position()

    @on(Input.Submitted, "#fm-move-to-pos-input")
    def on_move_to_pos_submitted(self):
        """输入框回车：等同于点击移动按钮"""
        self._move_book_to_input_position()

    def action_move_up(self) -> None:
        """快捷键 p: 上移当前行书籍一位"""
        if self._stage != "merge" or not self._crawled_books:
            return
        try:
            table = self.query_one("#fm-books-table", DataTable)
            cursor = table.cursor_row
        except Exception:
            return
        if cursor is None or cursor <= 0:
            return
        self._move_book_to_position(cursor, cursor - 1)

    def action_move_down(self) -> None:
        """快捷键 n: 下移当前行书籍一位"""
        if self._stage != "merge" or not self._crawled_books:
            return
        try:
            table = self.query_one("#fm-books-table", DataTable)
            cursor = table.cursor_row
        except Exception:
            return
        if cursor is None or cursor >= len(self._crawled_books) - 1:
            return
        self._move_book_to_position(cursor, cursor + 1)

    def _move_book_to_input_position(self) -> None:
        """
        将当前光标所在书籍移动到输入框中指定的行号位置（1-based）。
        点击「移动」按钮或在输入框回车均可触发。
        """
        if self._stage != "merge" or not self._crawled_books:
            return
        try:
            table = self.query_one("#fm-books-table", DataTable)
            cursor = table.cursor_row
        except Exception:
            return
        if cursor is None:
            return
        try:
            pos_input = self.query_one("#fm-move-to-pos-input", Input)
            raw = (pos_input.value or "").strip()
            if not raw:
                return
            target_pos = int(raw)
        except (ValueError, TypeError):
            self.notify(self.i18n.t('common.line_no'), severity="warning", timeout=2)
            return

        # 1-based 行号 -> 0-based 索引，并钳制到合法范围
        target_idx = target_pos - 1
        if target_idx < 0 or target_idx >= len(self._crawled_books):
            self.notify(
                self.i18n.t('fill_missing.books_in_table').format(count=len(self._crawled_books)),
                severity="warning",
                timeout=2,
            )
            return
        if target_idx == cursor:
            return

        self._move_book_to_position(cursor, target_idx)
        # 清空输入框，方便连续操作
        try:
            pos_input.value = ""
        except Exception:
            pass

    # ─── 数字键排序 + 快捷键（DataTable自带方向键导航） ──────

    def action_toggle_row(self) -> None:
        """空格键 - 选中或取消选中当前行"""
        if self._stage != "merge" or not self._crawled_books:
            return
        try:
            table = self.query_one("#fm-books-table", DataTable)
            cursor = table.cursor_row
            if cursor is None or not (0 <= cursor < len(self._crawled_books)):
                # 光标丢失时聚焦表格并回退首行，避免空格选中/取消完全失效
                try:
                    table.focus()
                    if table.rows:
                        table.move_cursor(row=0)
                        cursor = 0
                except Exception:
                    pass
            if cursor is not None and 0 <= cursor < len(self._crawled_books):
                nid = self._crawled_books[cursor].get('novel_id')
                if nid in self._selected_indices:
                    self._selected_indices.discard(nid)
                else:
                    self._selected_indices.add(nid)
                self._refresh_books_list_display()
        except Exception as e:
            logger.debug(f"切换选中状态失败: {e}")

    def on_key(self, event: events.Key) -> None:
        """键盘事件：1-0 排序（空格已由 action_toggle_row 处理）"""
        if self._stage != "merge" or not self._crawled_books:
            return

        total = len(self._crawled_books)

        try:
            table = self.query_one("#fm-books-table", DataTable)
            cursor = table.cursor_row
        except Exception:
            return

        # 数字键 1-0 排序（0=第10位）
        if event.key in ("1", "2", "3", "4", "5", "6", "7", "8", "9", "0"):
            target_pos = 9 if event.key == "0" else int(event.key) - 1
            if target_pos < total and cursor is not None and cursor >= 0 and cursor != target_pos:
                self._move_book_to_position(cursor, target_pos)
            event.stop()
            return

    @on(DataTable.HeaderSelected, "#fm-books-table")
    def on_books_table_header_selected(self, event: DataTable.HeaderSelected) -> None:
        """表格表头点击 —— 按列排序（参考合并详情弹窗）"""
        try:
            column_key = str(event.column_key.value or "")
            # 可排序列：书名、组别、选中状态
            sortable_columns = {"title", "group", "selected"}
            if column_key not in sortable_columns:
                return

            # 同列点击切换方向，新列默认升序
            if self._sort_column == column_key:
                self._sort_reverse = not self._sort_reverse
            else:
                self._sort_column = column_key
                self._sort_reverse = False

            self._sort_books_by_column(column_key, self._sort_reverse)
            self._refresh_books_list_display()
        except Exception as e:
            logger.error(f"表头点击排序失败: {e}")

    def _sort_books_by_column(self, column_key: str, reverse: bool) -> None:
        """根据指定列对爬取书籍排序（直接修改 self._crawled_books 顺序）。

        选中集与分组均基于 novel_id 身份存储，排序原地重排后自动跟随，无需迁移。
        """
        from urllib.parse import unquote

        def get_sort_key(book: Dict[str, Any]):
            if column_key == "title":
                # 复用底层「卷序 + 章节号」自然阅读顺序键，与合并详情一致
                vk = SmartTitleUtils._volume_chapter_key(book.get('title', book.get('novel_title', '')))
                return vk
            elif column_key == "group":
                # 组别顺序：F(前置) < M(中间) < B(后置) < 未分配
                nid = book.get('novel_id')
                order = {self.GROUP_FRONT: 0, self.GROUP_MIDDLE: 1, self.GROUP_BACK: 2}
                for gkey, gdata in self._insert_groups.items():
                    if nid in gdata["books"]:
                        return order.get(gkey, 9)
                return 9  # 未分配排最后
            elif column_key == "selected":
                return 1 if book.get('novel_id') in self._selected_indices else 0
            return 0

        self._crawled_books.sort(key=get_sort_key, reverse=reverse)

    def _move_book_to_position(self, from_idx: int, to_idx: int) -> None:
        """
        将书籍列表中 from_idx 位置的元素移动到 to_idx 位置。
        同时更新所有依赖原始索引的数据结构（选中集、分组）。
        """
        if from_idx < 0 or from_idx >= len(self._crawled_books):
            return
        to_idx = max(0, min(to_idx, len(self._crawled_books) - 1))

        # 1. 移动书籍（原地重排，书籍身份 novel_id 不变，选中集与分组基于身份自动跟随，无需迁移）
        book = self._crawled_books.pop(from_idx)
        self._crawled_books.insert(to_idx, book)

        # 2. 刷新显示（光标跟随到新位置 to_idx）
        self._refresh_books_list_display(restore_cursor=True, target_cursor=to_idx)

        # 显示提示信息
        display_key = "0" if to_idx == 9 else str(to_idx + 1)
        book_title = book.get('title', book.get('novel_title', f'#{to_idx+1}'))
        self.notify(
            self.i18n.t('fill_missing.sort_moved').format(key=display_key, title=book_title),
            severity="information",
            timeout=2,
        )

    @on(Button.Pressed, "#fm-assign-front-btn")
    def on_assign_front(self):
        """将选中的书籍分配到前置组"""
        self._assign_selected_to_group(self.GROUP_FRONT)

    @on(Button.Pressed, "#fm-assign-middle-btn")
    def on_assign_middle(self):
        """将选中的书籍分配到中间组"""
        self._assign_selected_to_group(self.GROUP_MIDDLE)

    @on(Button.Pressed, "#fm-assign-back-btn")
    def on_assign_back(self):
        """将选中的书籍分配到后置组"""
        self._assign_selected_to_group(self.GROUP_BACK)

    def _assign_selected_to_group(self, group_key: str) -> None:
        """
        将当前选中的书籍分配到指定组（覆盖语义）。

        规则：
        - 再次点击分配即「覆盖」目标组：目标组原有内容被丢弃，只保留本次选中集合
        - 组内顺序始终按左侧列表当前顺序重排，左侧调整排序后重新分配即可修正组内顺序
        - 选中的书籍会同时从其他组中移除，避免同一本书出现在多个组
        """
        if not self._selected_indices:
            self.notify(self.i18n.t('fill_missing.no_selection_hint'), severity="warning", timeout=2)
            return

        selected_nids = set(self._selected_indices)
        target_group = self._insert_groups[group_key]
        old_nids = list(target_group.get("books") or [])

        # 从所有其他组移除这些 novel_id（避免同一本书同时属于多个组）
        for gk, gv in self._insert_groups.items():
            if gk != group_key:
                gv["books"] = [nid for nid in gv["books"] if nid not in selected_nids]

        # 覆盖目标组：完全以本次选中集合为准，顺序沿用左侧列表当前顺序
        target_group["books"] = [
            b.get('novel_id')
            for b in self._crawled_books
            if b.get('novel_id') in selected_nids
        ]

        # 本次是否产生了「替换」效果（原组有内容且内容/顺序发生了变化）
        overwritten = len(old_nids) > 0 and old_nids != target_group["books"]

        # 清空选择
        self._selected_indices.clear()

        # 刷新显示
        self._refresh_books_list_display()
        self._refresh_group_display()

        # 提示
        gname = {self.GROUP_FRONT: self.i18n.t('fill_missing.group_front'),
                 self.GROUP_MIDDLE: self.i18n.t('fill_missing.group_middle'),
                 self.GROUP_BACK: self.i18n.t('fill_missing.group_back')}.get(group_key, group_key)
        count = len(target_group["books"])
        if overwritten:
            self.notify(
                self.i18n.t('fill_missing.assigned_overwrite_msg').format(gname=gname, count=count),
                timeout=2,
            )
        else:
            self.notify(self.i18n.t('fill_missing.assigned_msg').format(gname=gname, count=count), timeout=2)

        # 分配完成后自动触发智能标题（填充合并后的新书名）
        self._apply_smart_title()

    # ─── 分组清空（右侧按钮） ───────────────────────────────

    @on(Button.Pressed, "#fm-clear-groups-btn")
    def on_clear_groups(self):
        """一键清空前/中/后三个分组"""
        cleared_nids: List[str] = []
        for gk in (self.GROUP_FRONT, self.GROUP_MIDDLE, self.GROUP_BACK):
            cleared_nids.extend(self._clear_group(gk))

        if not cleared_nids:
            self.notify(self.i18n.t('fill_missing.no_group_to_clear'), severity="warning", timeout=2)
            return

        self._after_clear_operation(len(cleared_nids))
        self.notify(self.i18n.t('fill_missing.cleared_groups_msg').format(count=len(cleared_nids)), timeout=2)

    def _clear_group(self, group_key: str) -> List[str]:
        """
        清空指定分组。

        清空后会把组内书籍重新勾选到左侧列表，方便调整排序后再次分配覆盖。
        返回被移除的 novel_id 列表。
        """
        group = self._insert_groups[group_key]
        nids = list(group.get("books") or [])
        if not nids:
            return []

        # 清空组内书籍（中间组的行号保留，避免重复设置）
        group["books"] = []

        # 重新勾选到左侧，便于重新排序后再次分配
        for nid in nids:
            self._selected_indices.add(nid)

        return nids

    def _after_clear_operation(self, count: int) -> None:
        """清空后的统一刷新：左侧列表、右侧分组显示与智能标题"""
        self._refresh_books_list_display()
        self._refresh_group_display()
        if count:
            self._apply_smart_title()

    # ─── 中间组行号设置 ─────────────────────────────────────

    @on(Button.Pressed, "#fm-middle-preview-btn")
    def on_middle_preview(self):
        """预览中间组指定行号附近的内容"""
        try:
            line_input = self.query_one("#fm-middle-line-input", Input)
            raw_val = line_input.value.strip()
            if not raw_val:
                self.notify(self.i18n.t('fill_missing.enter_line_number'), severity="warning", timeout=2)
                return
            try:
                line_num = int(raw_val)
                if line_num < 0:
                    line_num = 1
                self._insert_groups[self.GROUP_MIDDLE]["line"] = line_num
                self._show_line_context(line_num)
            except ValueError:
                self.notify(self.i18n.t('fill_invalid_line_number'), severity="error", timeout=2)
        except Exception as e:
            logger.error(f"中间行预览失败: {e}")

    @on(Input.Submitted, "#fm-middle-line-input")
    def on_middle_line_submitted(self):
        """中间行号回车触发预览"""
        self.on_middle_preview()

    def _get_preview_content_width(self) -> int:
        """动态计算预览区内容列的最大可用宽度"""
        try:
            # 尝试获取应用/终端的实际宽度
            app_width = 120  # 默认值
            if self.app and hasattr(self.app, 'size') and self.app.size:
                app_width = self.app.size.width
            elif hasattr(self, 'size') and self.size:
                app_width = self.size.width

            # 减去行号列宽度（6）、边距（约10）、表格边框等
            content_width = max(60, app_width - 18)
            # 限制最大宽度，避免过宽影响布局
            return min(content_width, self.PREVIEW_CONTENT_BASE_WIDTH)
        except Exception:
            return self.PREVIEW_CONTENT_BASE_WIDTH

    def _show_line_context(self, line_num: int) -> None:
        """显示指定行的上下文内容到 DataTable"""
        if not self._target_lines:
            return
        try:
            table = self.query_one("#fm-preview-content", DataTable)
            table.clear(columns=True)

            content_width = self._get_preview_content_width()
            table.add_column("#", key="line_num", width=6)
            table.add_column(
                self.i18n.t('fill_missing.preview_content_col'),
                key="content",
                width=content_width,
            )

            start = max(1, line_num - self.PREVIEW_CONTEXT_LINES)
            end = min(len(self._target_lines), line_num + self.PREVIEW_CONTEXT_LINES)
            for i in range(start, end + 1):
                text = self._target_lines[i - 1].rstrip()
                row_str = str(i)
                if i == line_num:
                    row_str = f">>> {row_str}"
                table.add_row(row_str, text, key=str(i))
        except Exception as e:
            logger.error(f"显示行上下文失败: {e}")

    # ─── 搜索与预览 ─────────────────────────────────────────

    @on(Button.Pressed, "#fm-search-btn")
    def on_search(self):
        """在目标文件中搜索关键词"""
        try:
            search_input = self.query_one("#fm-search-input", Input)
            keyword = search_input.value.strip()
            if not keyword:
                self.notify(self.i18n.t('fill_missing.enter_search_keyword'), severity="warning", timeout=2)
                return
            self._do_search(keyword)
        except Exception as e:
            logger.error(f"搜索失败: {e}")

    @on(Button.Pressed, "#fm-load-preview-btn")
    def on_load_preview(self):
        """重新加载完整预览"""
        self._load_target_preview()

    @on(Button.Pressed, "#fm-visual-merge-btn")
    def on_visual_merge(self):
        """在浏览器中打开可视化拖拽补足缺失章节页面"""
        self._open_visual_merge()

    @on(Button.Pressed, "#fm-search-chapters-btn")
    def on_search_chapters(self):
        """搜索章节：使用网站配置的搜索连接地址，以被补足缺失章节书籍书名为关键词搜索"""
        self._open_search_chapters(self.target_book.get('novel_title', '') or '')

    def _open_visual_merge(self) -> None:
        """启动浏览器可视化补足缺失章节工具"""
        try:
            # 确保有目标文件内容
            if not self._target_lines:
                t_file = self.target_book.get('file_path', '')
                if t_file and os.path.exists(t_file):
                    with open(t_file, 'r', encoding='utf-8') as f:
                        self._target_lines = f.readlines()
                else:
                    self.notify(self.i18n.t('fill_missing.no_target_for_visual'), severity="warning", timeout=3)
                    return

            helper = VisualMergeHelper.get_instance()

            # 定义回调：浏览器确认后更新分组数据
            def on_visual_result(data: Dict[str, Any]) -> None:
                self._apply_visual_merge_result(data)

            success = helper.open_visual_merge(
                target_file_path=self.target_book.get('file_path', ''),
                target_lines=self._target_lines,
                crawled_books=self._crawled_books,
                existing_groups={
                    "front": {"books": self._nids_to_indices(self._insert_groups[self.GROUP_FRONT]["books"]), "line": None},
                    "middle": {"books": self._nids_to_indices(self._insert_groups[self.GROUP_MIDDLE]["books"]), "line": self._insert_groups[self.GROUP_MIDDLE]["line"]},
                    "back": {"books": self._nids_to_indices(self._insert_groups[self.GROUP_BACK]["books"]), "line": None},
                },
                callback=on_visual_result,
            )

            if success:
                self.notify(
                    self.i18n.t('fill_missing.visual_merge_opened'),
                    severity="information",
                    timeout=4,
                )
            else:
                self.notify(self.i18n.t('fill_missing.visual_merge_failed'), severity="error", timeout=3)

        except Exception as e:
            logger.error(f"打开可视化补足缺失章节失败: {e}")
            self.notify(f"{self.i18n.t('fill_missing.visual_merge_failed')}: {e}", severity="error", timeout=4)

    def _apply_visual_merge_result(self, data: Dict[str, Any]) -> None:
        """应用从浏览器返回的可视化补足缺失章节结果"""
        try:
            # 清空现有分组
            for gkey in (self.GROUP_FRONT, self.GROUP_MIDDLE, self.GROUP_BACK):
                self._insert_groups[gkey]["books"] = []

            # 应用前置区书籍（分组存储基于 novel_id，与列表渲染/排序语义一致）
            front_books = data.get("front_books") or []
            for book in front_books:
                nid = book.get("novel_id")
                if nid and nid not in self._insert_groups[self.GROUP_FRONT]["books"]:
                    self._insert_groups[self.GROUP_FRONT]["books"].append(nid)

            # 应用中间区书籍 + 行号
            middle_books = data.get("middle_books") or []
            for book in middle_books:
                nid = book.get("novel_id")
                if nid and nid not in self._insert_groups[self.GROUP_MIDDLE]["books"]:
                    self._insert_groups[self.GROUP_MIDDLE]["books"].append(nid)
            mid_line = data.get("middle_line")
            if mid_line is not None:
                self._insert_groups[self.GROUP_MIDDLE]["line"] = int(mid_line)
                # 同步行号到输入框
                try:
                    line_input = self.query_one("#fm-middle-line-input", Input)
                    line_input.value = str(mid_line)
                except Exception:
                    pass
                # 高亮显示该行上下文
                self._show_line_context(int(mid_line))

            # 应用后置区书籍
            back_books = data.get("back_books") or []
            for book in back_books:
                nid = book.get("novel_id")
                if nid and nid not in self._insert_groups[self.GROUP_BACK]["books"]:
                    self._insert_groups[self.GROUP_BACK]["books"].append(nid)

            # 应用新标题
            new_title = data.get("new_title")
            if new_title:
                try:
                    name_input = self.query_one("#fm-new-name-input", Input)
                    name_input.value = new_title
                except Exception:
                    pass

            # 刷新所有显示
            self._refresh_books_list_display()
            self._refresh_group_display()

            f_count = len(self._insert_groups[self.GROUP_FRONT]["books"])
            m_count = len(self._insert_groups[self.GROUP_MIDDLE]["books"])
            b_count = len(self._insert_groups[self.GROUP_BACK]["books"])

            self.notify(
                get_global_i18n().t('fill_missing.visual_merge_applied').format(
                    front=f_count, middle=m_count, back=b_count, line=mid_line or "-"
                ),
                severity="success",
                timeout=5,
            )
            logger.info(
                f"可视化补足缺失章节结果已应用: 前{f_count}+中{m_count}@L{mid_line or '?'}+后{b_count}"
            )
            
            # 自动执行合并
            self.app.call_later(self._confirm_merge_with_preview)

        except Exception as e:
            logger.error(f"应用可视化补足缺失章节结果失败: {e}", exc_info=True)
            self.notify(f"应用失败: {e}", severity="error", timeout=3)

    @on(Input.Submitted, "#fm-search-input")
    def on_search_submitted(self):
        """搜索框回车触发搜索"""
        self.on_search()

    def action_search_preview(self):
        """快捷键 / 触发搜索框聚焦"""
        try:
            search_input = self.query_one("#fm-search-input", Input)
            search_input.focus()
        except Exception:
            pass

    def _load_target_preview(self) -> None:
        """加载目标文件内容到预览区（DataTable）"""
        try:
            t_file = self.target_book.get('file_path', '')
            table = self.query_one("#fm-preview-content", DataTable)
            table.clear(columns=True)

            content_width = self._get_preview_content_width()

            if not t_file or not os.path.exists(t_file):
                table.add_column("#", key="line_num", width=6)
                table.add_column(
                    self.i18n.t('fill_missing.preview_content_col'),
                    key="content",
                    width=content_width,
                )
                table.add_row("?", f"  {self.i18n.t('fill_missing.file_not_found_for_preview')}", key="err")
                self._target_lines = []
                return

            with open(t_file, 'r', encoding='utf-8') as f:
                self._target_lines = f.readlines()

            # 定义列（动态宽度）
            table.add_column("#", key="line_num", width=6)
            table.add_column(
                self.i18n.t('fill_missing.preview_content_col'),
                key="content",
                width=content_width,
            )

            total = len(self._target_lines)
            display_count = min(total, self.PREVIEW_MAX_LINES)
            for i in range(display_count):
                line_text = self._target_lines[i].rstrip()
                row_key = str(i + 1)  # 用行号作为 key
                table.add_row(str(i + 1), line_text, key=row_key)

            if total > self.PREVIEW_MAX_LINES:
                table.add_row(
                    "",
                    f"  ... {self.i18n.t('fill_missing.more_lines').format(more=total - self.PREVIEW_MAX_LINES)}",
                    key="more",
                )

        except Exception as e:
            logger.error(f"加载预览失败: {e}")
            try:
                table = self.query_one("#fm-preview-content", DataTable)
                table.clear(columns=True)
                content_width = self._get_preview_content_width()
                table.add_column("#", key="line_num", width=6)
                table.add_column(
                    self.i18n.t('fill_missing.preview_content_col'),
                    key="content",
                    width=content_width,
                )
                table.add_row("?", f"  Error: {e}", key="err")
            except Exception:
                pass
            self._target_lines = []

    def _do_search(self, keyword: str) -> None:
        """执行搜索，保存全部匹配结果，显示当前匹配项"""
        if not self._target_lines:
            self._load_target_preview()

        # 搜索全部匹配
        keyword_lower = keyword.lower()
        matches = []
        for idx, line in enumerate(self._target_lines):
            if keyword_lower in line.lower():
                matches.append(idx + 1)  # 1-based 行号

        self._search_matches = matches
        self._current_search_keyword = keyword

        if not matches:
            self._search_current_match = -1
            self._update_search_nav_ui()
            self._update_status_text(self.i18n.t('common.no_match'))
            return

        # 默认显示第一个匹配
        self._search_current_match = 0
        self._display_current_search_result()

    def _display_current_search_result(self) -> None:
        """显示当前搜索结果的上下文到 DataTable（带导航状态）"""
        if not self._search_matches or self._search_current_match < 0 or self._search_current_match >= len(self._search_matches):
            return

        line_num = self._search_matches[self._search_current_match]
        table = self.query_one("#fm-preview-content", DataTable)
        table.clear(columns=True)

        total = len(self._search_matches)
        kw = self._current_search_keyword or ""
        content_width = self._get_preview_content_width()

        # 表头行作为状态提示（动态宽度）
        table.add_column("#", key="line_num", width=6)
        table.add_column(
            self.i18n.t('fill_missing.preview_content_col'),
            key="content",
            width=content_width,
        )

        # 状态行
        status_text = f"🔍 {self.i18n.t('fill_missing.search_result_nav').format(current=self._search_current_match + 1, total=total, kw=kw)}"
        table.add_row("", status_text, key="status")

        # 上下文行
        start = max(0, line_num - self.PREVIEW_CONTEXT_LINES)
        end = min(len(self._target_lines), line_num + self.PREVIEW_CONTEXT_LINES)
        for i in range(start, end):
            line_text = self._target_lines[i].rstrip()
            row_num_str = str(i + 1)
            if i == line_num - 1:
                row_num_str = f">>> {row_num_str}"
            table.add_row(row_num_str, line_text, key=str(i + 1))

        # 自动填入中间组行号
        self._insert_groups[self.GROUP_MIDDLE]["line"] = line_num
        try:
            line_input = self.query_one("#fm-middle-line-input", Input)
            line_input.value = str(line_num)
        except Exception:
            pass

        # 更新导航按钮状态和标签
        self._update_search_nav_ui()

    def _update_search_nav_ui(self) -> None:
        """更新搜索导航 UI（标签文字、按钮可用状态）"""
        try:
            label = self.query_one("#fm-search-match-label", Label)
            prev_btn = self.query_one("#fm-search-prev-btn", Button)
            next_btn = self.query_one("#fm-search-next-btn", Button)
            set_pos_btn = self.query_one("#fm-set-insert-pos-btn", Button)

            total = len(self._search_matches)
            if total > 0 and 0 <= self._search_current_match < total:
                label.update(f"{self._search_current_match + 1}/{total}")
                prev_btn.disabled = (self._search_current_match <= 0)
                next_btn.disabled = (self._search_current_match >= total - 1)
                set_pos_btn.disabled = False
            else:
                label.update("")
                prev_btn.disabled = True
                next_btn.disabled = True
                set_pos_btn.disabled = True
        except Exception:
            pass

    # ─── 搜索导航按钮事件 ─────────────────────────────────

    @on(Button.Pressed, "#fm-search-prev-btn")
    def on_search_prev(self):
        """上一条搜索结果"""
        if self._search_current_match > 0:
            self._search_current_match -= 1
            self._display_current_search_result()

    @on(Button.Pressed, "#fm-search-next-btn")
    def on_search_next(self):
        """下一条搜索结果"""
        if self._search_matches and self._search_current_match < len(self._search_matches) - 1:
            self._search_current_match += 1
            self._display_current_search_result()

    @on(Button.Pressed, "#fm-set-insert-pos-btn")
    def on_set_insert_pos(self):
        """将当前搜索结果行号设为中间组插入位置（并提示确认）"""
        if not self._search_matches or self._search_current_match < 0 or self._search_current_match >= len(self._search_matches):
            return
        line_num = self._search_matches[self._search_current_match]
        self._insert_groups[self.GROUP_MIDDLE]["line"] = line_num
        try:
            line_input = self.query_one("#fm-middle-line-input", Input)
            line_input.value = str(line_num)
        except Exception:
            pass
        self.notify(
            self.i18n.t('fill_missing.insert_pos_set').format(line=line_num),
            severity="information",
            timeout=2,
        )

    # ─── 预览 DataTable 行点击事件 ─────────────────────────

    @on(DataTable.RowSelected, "#fm-preview-content")
    def on_preview_row_selected(self, event: DataTable.RowSelected) -> None:
        """点击预览区行号 → 自动填入中间组插入位置"""
        try:
            row_key = str(event.row_key.value) if event.row_key else ""
            if not row_key or not row_key.isdigit():
                return
            line_num = int(row_key)
            if line_num < 1:
                return

            # 设为中间组行号
            self._insert_groups[self.GROUP_MIDDLE]["line"] = line_num
            line_input = self.query_one("#fm-middle-line-input", Input)
            line_input.value = str(line_num)

            # 高亮提示
            self.notify(
                self.i18n.t('fill_missing.preview_line_clicked').format(line=line_num),
                severity="information",
                timeout=2,
            )
        except Exception as e:
            logger.debug(f"预览行点击处理失败: {e}")

    # ─── 快速定位 Select ──────────────────────────────────────

    @on(Select.Changed, "#fm-quick-pos-select")
    def on_quick_pos_changed(self, event: Select.Changed):
        """快速定位下拉框：开头 / 中间(50%) / 末尾"""
        if not self._target_lines or event.value is None or not event.value:
            return
        total_lines = len(self._target_lines)
        pos = event.value  # "beginning" | "middle" | "end"
        if pos == "beginning":
            target = 1
        elif pos == "middle":
            target = max(1, total_lines // 2)
        elif pos == "end":
            target = max(1, total_lines)
        else:
            return

        self._insert_groups[self.GROUP_MIDDLE]["line"] = target
        try:
            line_input = self.query_one("#fm-middle-line-input", Input)
            line_input.value = str(target)
        except Exception:
            pass
        # 显示该位置的上下文预览
        self._show_line_context(target)
        self.notify(
            self.i18n.t('fill_missing.quick_pos_applied').format(pos=pos, line=target),
            severity="information",
            timeout=2,
        )
        # 重置下拉框为空白状态，避免下次误操作
        try:
            sel = self.query_one("#fm-quick-pos-select", Select)
            sel.value = ""
        except Exception:
            pass

    # ─── CrawlerManager ─────────────────────────────────────

    def _get_crawler_manager(self):
        if self._crawler_manager is None:
            try:
                from src.core.crawler_manager import CrawlerManager
                self._crawler_manager = CrawlerManager()
                self._crawler_manager.register_status_callback(self._on_crawl_status_change)
                self._crawler_manager.register_notification_callback(self._on_crawl_success_notify)
            except Exception as e:
                logger.error(f"初始化 CrawlerManager 失败: {e}")
        return self._crawler_manager

    # ─── 爬取状态回调 ─────────────────────────────────────

    def _on_crawl_status_change(self, task_id: str, task: Any) -> None:
        try:
            from src.core.crawler_manager import CrawlStatus
            is_final = task.status in (CrawlStatus.COMPLETED, CrawlStatus.FAILED, CrawlStatus.STOPPED)
            # 当前任务匹配：正常处理
            if task_id == self.current_task_id:
                if is_final:
                    self.is_crawling = False
                    self.current_task_id = None
                    # 立即恢复按钮状态（不依赖 _on_crawl_completed，避免其因弹窗未挂载等原因
                    # 提前 return 后按钮永远停在“正在爬取中”，需手动停止）
                    self._update_crawl_button_state()
                    if task.status == CrawlStatus.COMPLETED:
                        self.app.call_later(self._on_crawl_completed)
                        self.app.call_later(self._check_and_continue_crawl)
                    elif task.status == CrawlStatus.FAILED:
                        self.app.call_later(self.notify, self.i18n.t('crawler.crawl_failed'), severity="error", timeout=3)
                return
            # 兜底：收到最终状态，但 task_id 与当前记录的不一致（如分批续爬导致任务 ID 变化、
            # 或多入口并发覆盖），且当前记录的任务其实已经结束，却仍卡在“正在爬取”状态。
            # 此时强制结束爬取状态并恢复按钮，避免需手动停止。
            if is_final and self.is_crawling:
                cm = self._get_crawler_manager()
                t = cm.get_task_by_id(self.current_task_id) if cm and self.current_task_id else None
                if t is None or t.status in (CrawlStatus.COMPLETED, CrawlStatus.FAILED, CrawlStatus.STOPPED):
                    self.is_crawling = False
                    self.current_task_id = None
                    self._update_crawl_button_state()
        except Exception as e:
            logger.error(f"爬取状态回调失败: {e}")

    def _on_crawl_completed(self) -> None:
        # 弹窗已卸载时跳过（后台爬取可能仍在继续，挂起的刷新无需执行）
        if not self.is_attached:
            return
        try:
            self._update_crawl_button_state()
            self.notify(self.i18n.t('crawler.crawl_success'), timeout=3)
            novel_id_input = self.query_one("#fm-novel-id-input", Input)
            remaining = novel_id_input.value.strip()
            if not remaining:
                # 输入框为空，收集所有已爬取书籍并进入合并模式
                count = self._collect_crawled_books(reset=False)
                if self._crawled_books:
                    self._switch_to_merge_stage()
                    name_input = self.query_one("#fm-new-name-input", Input)
                    if not name_input.value.strip():
                        suggested = self._suggest_merged_name()
                        if suggested:
                            name_input.value = suggested
                else:
                    self._update_status_text(self.i18n.t('fill_missing.no_valid_new_files'))
            else:
                # 还有剩余 ID，增量收集当前已完成的书籍到表格
                count = self._collect_crawled_books(reset=False)
                self._update_status_text(
                    f"{self.i18n.t('fill_missing.crawl_completed')}  |  {self.i18n.t('fill_missing.books_in_table').format(count=len(self._crawled_books))}"
                )
        except Exception as e:
            logger.error(f"爬取完成回调失败: {e}")

    def _collect_crawled_books(self, reset: bool = False) -> int:
        """
        从爬取历史中收集已成功爬取的书籍并追加到列表。
        单屏模式下支持增量追加（不重置已有数据）。

        注意：只收集本次爬取涉及的小说（self._crawling_novel_ids 范围内的书），
        不再全量对比整站爬取记录。否则会把该站点“之前爬过、但不在本次输入框”
        的历史书也一并加入表格（用户期望：表格只含本次添加并爬取的书籍）。
        每本书的成功通知已通过 _on_crawl_success_notify 即时入表，这里仅对
        即时通知可能漏掉的具体小说做一次查库补齐兜底，不使用 limit 限制。
        返回本次新收集的数量。
        """
        if not self.db_manager:
            return 0

        if reset:
            self._crawled_books = []
            self._selected_indices = set()
            self._insert_groups = {
                self.GROUP_FRONT: {"books": [], "line": None},
                self.GROUP_MIDDLE: {"books": [], "line": None},
                self.GROUP_BACK: {"books": [], "line": None},
            }

        existing_nids = {b['novel_id'] for b in self._crawled_books}
        added_count = 0

        try:
            site_id = self.novel_site.get('id')
            if not site_id:
                return 0

            # 仅遍历本次爬取涉及的小说ID集合，逐本查库补齐，避免引入整站历史书
            target_ids = [str(n) for n in self._crawling_novel_ids] if self._crawling_novel_ids else []
            for nid in target_ids:
                if not nid or nid in existing_nids:
                    continue  # 已在列表中，跳过
                try:
                    recs = self.db_manager.get_crawl_history_by_novel_id(site_id, nid)
                except Exception:
                    recs = []
                for rec in recs:
                    if rec.get('status') == 'success' and rec.get('file_path'):
                        fp = rec.get('file_path', '')
                        if fp and os.path.exists(fp):
                            self._crawled_books.append({
                                'novel_id': nid,
                                'title': rec.get('novel_title', nid),
                                'file_path': fp,
                                'record_id': rec.get('id'),
                                'crawl_time': rec.get('crawl_time', ''),
                            })
                            existing_nids.add(nid)
                            added_count += 1
                            break

            logger.info(f"收集到 {len(self._crawled_books)} 本有效的新爬取书籍（本轮新增 {added_count} 本）")

            # 按自然阅读顺序排序（章节号升序优先，无章节号的书按书名正序），与合并详情弹窗一致
            self._sort_crawled_books_by_chapter()

            # 刷新 DataTable 显示
            if self._crawled_books:
                self._refresh_books_list_display()
                self._refresh_group_display()

            return added_count

        except Exception as e:
            logger.error(f"收集已爬取书籍失败: {e}")
            return 0

    def _sort_crawled_books_by_chapter(self) -> None:
        """按章节号对候选书籍进行智能升序排序（便于查看/选择）。

        使用与合并详情弹窗一致的 SmartTitleUtils.sort_books_by_chapter：
        - 能提取到章节号（如 1-5、10-15）的书籍按 (start, end) 升序排在前面；
        - 无法提取章节号的书籍按书名正序排在末尾，避免个别解析失败导致整体不排序。
        失败则回退纯书名正序。
        """
        if len(self._crawled_books) < 2:
            return
        try:
            sorted_books, _ = SmartTitleUtils.sort_books_by_chapter(self._crawled_books, title_key='title')
            self._crawled_books = sorted_books
        except Exception as e:
            logger.debug(f"章节排序失败，回退字母序: {e}")
            self._crawled_books.sort(key=lambda b: b.get('title', b.get('novel_title', '')).lower())
        # 程序化排序会覆盖用户点列头产生的排序，清空列头排序状态避免箭头指示错位
        self._sort_column = None
        # 选中集与分组均基于 novel_id 身份，排序原地重排后自动跟随，无需迁移；仅重绘
        self._refresh_books_list_display()
        self._refresh_group_display()

    def _sort_crawled_books_by_crawl_time(self) -> None:
        """按爬取时间倒序排序（最新爬取的书籍排在最前）"""
        if len(self._crawled_books) < 2:
            return
        # crawl_time 为 ISO 格式字符串（datetime.isoformat），字典序即时间序；
        # 缺失 crawl_time 的书籍排到末尾（reverse 时空串最小）
        self._crawled_books.sort(
            key=lambda b: b.get('crawl_time', '') or '',
            reverse=True,
        )
        # 程序化排序会覆盖用户点列头产生的排序，清空列头排序状态避免箭头指示错位
        self._sort_column = None
        # 选中集与分组均基于 novel_id 身份，排序原地重排后自动跟随，无需迁移；仅重绘
        self._refresh_books_list_display()
        self._refresh_group_display()

    def _check_and_continue_crawl(self) -> None:
        try:
            if self.is_crawling:
                return
            novel_id_input = self.query_one("#fm-novel-id-input", Input)
            novel_ids_input = novel_id_input.value.strip()
            if not novel_ids_input:
                return
            from urllib.parse import unquote
            novel_ids = [unquote(id.strip()) for id in novel_ids_input.split(',') if id.strip()]
            if not novel_ids:
                return
            logger.info(f"检测到输入框中还有 {len(novel_ids)} 个书籍ID，自动继续爬取")
            self.app.call_later(self._start_crawl)
        except Exception as e:
            logger.error(f"检查并继续爬取失败: {e}")

    def _on_crawl_success_notify(self, task_id: str, novel_id: str, novel_title: str, already_exists: bool, file_path: str = '') -> None:
        try:
            self.app.call_later(self._remove_id_from_input, novel_id)
            self.app.call_later(self.notify, f"{self.i18n.t('crawler.crawl_success')}: {novel_title}", timeout=2)
            # 收到爬取成功通知时，直接把这本书加入 DataTable（去重），不依赖事后查库。
            # 原因：already_exists=True（文件已存在/之前爬过）或非连载模式跳过增量爬取时，
            # crawler_manager 不会把本次结果写入 crawl_history，导致“提示爬取成功却没进表格”。
            # 通知回调已携带 novel_id / novel_title / file_path，可直接入表，且对“已存在的书”
            # 同样生效（用户期望：不论新书还是补全书都应进入合并表格）。
            if novel_id:
                self.app.call_later(self._add_crawled_book_to_table, novel_id, novel_title, file_path)
        except Exception:
            pass

    def _add_crawled_book_to_table(self, novel_id: str, novel_title: str, file_path: str) -> None:
        """将一本已成功爬取（含已存在书补足缺失章节）的书直接加入 DataTable，按 novel_id 去重"""
        try:
            if not self.is_attached:
                return
            existing_nids = {b['novel_id'] for b in self._crawled_books}
            if novel_id in existing_nids:
                return
            # 若通知未携带 file_path，尝试从数据库补充（兼容兜底）
            fp = file_path
            if not fp and self.db_manager:
                site_id = self.novel_site.get('id')
                if site_id:
                    recs = self.db_manager.get_crawl_history_by_novel_id(site_id, novel_id)
                    for rec in recs:
                        if rec.get('status') == 'success' and rec.get('file_path'):
                            fp = rec.get('file_path', '')
                            break
            self._crawled_books.append({
                'novel_id': novel_id,
                'title': novel_title or novel_id,
                'file_path': fp or '',
                'record_id': None,
                'crawl_time': '',
            })
            logger.info(f"成功加入表格: {novel_title} ({novel_id})，当前共 {len(self._crawled_books)} 本")
            # 按自然阅读顺序排序（章节号升序优先，无章节号的书按书名正序），与合并详情弹窗一致
            self._sort_crawled_books_by_chapter()
        except Exception as e:
            logger.debug(f"加入表格失败: {e}")

    def _remove_id_from_input(self, novel_id: str) -> None:
        try:
            from urllib.parse import unquote
            decoded_id = unquote(novel_id)
            inp = self.query_one("#fm-novel-id-input", Input)
            current = inp.value.strip()
            ids = [unquote(id.strip()) for id in current.split(',') if id.strip()]
            filtered = [id for id in ids if id != decoded_id]
            inp.value = ', '.join(filtered) + ',' if filtered else ''
            inp.action_end()
        except Exception as e:
            logger.debug(f"移除ID失败: {e}")

    # ─── 智能预检：复用已爬取记录 ────────────────────────────

    def _precheck_existing_crawls(self, novel_ids: List[str]) -> tuple:
        """
        检查每个ID是否已有成功的爬取记录且文件存在。
        返回 (cached_books_info, uncached_ids)：
          - cached_books_info: 已缓存的书籍信息列表（可直接加入 _crawled_books）
          - uncached_ids: 需要实际爬取的 ID 列表
        """
        cached = []
        need_crawl = []
        if not self.db_manager or not novel_ids:
            return [], list(novel_ids)

        site_id = self.novel_site.get('id')
        if not site_id:
            return [], list(novel_ids)

        # 已有ID集合，避免重复添加
        existing_nids = {str(b.get('novel_id', '')) for b in self._crawled_books}

        try:
            all_history = self.db_manager.get_crawl_history_by_site(site_id, limit=200)
            if not all_history:
                return [], list(novel_ids)

            # 构建 novel_id → 最新成功记录的映射
            nid_to_record = {}
            for rec in reversed(all_history):
                if rec.get('status') != 'success' or not rec.get('file_path'):
                    continue
                nid = str(rec.get('novel_id', ''))
                if nid and nid not in nid_to_record:
                    nid_to_record[nid] = rec

            for nid in novel_ids:
                if nid in existing_nids or nid in [b['novel_id'] for b in cached]:
                    continue  # 已处理过，跳过
                rec = nid_to_record.get(nid)
                if rec:
                    fp = rec.get('file_path', '')
                    if fp and os.path.exists(fp):
                        cached.append({
                            'novel_id': nid,
                            'title': rec.get('novel_title', nid),
                            'file_path': fp,
                            'record_id': rec.get('id'),
                        })
                        self.notify(
                            self.i18n.t('fill_missing.cached_found').format(title=rec.get('novel_title', nid)),
                            severity="information",
                            timeout=2,
                        )
                        logger.info(f"智能预检: ID {nid} 已有爬取记录，直接复用")
                    else:
                        need_crawl.append(nid)
                else:
                    need_crawl.append(nid)

            # 将缓存的结果追加到 _crawled_books 并立即刷新表格
            if cached:
                self._crawled_books.extend(cached)
                for b in cached:
                    existing_nids.add(b['novel_id'])
                # 按章节号升序排序（保持列表有序）
                self._sort_crawled_books_by_chapter()
                # 立即刷新 DataTable 显示
                self._refresh_books_list_display()

            return cached, need_crawl

        except Exception as e:
            logger.error(f"智能预检失败: {e}")
            return [], list(novel_ids)

    # ─── 爬取控制 ─────────────────────────────────────────

    def _update_crawl_button_state(self) -> None:
        try:
            btn = self.query_one("#fm-toggle-crawl-btn", Button)
            if self._waiting_for_id:
                # 等待书籍ID模式：显示等待文案，仍可点击停止
                btn.label = self.i18n.t('crawler.waiting_for_id'); btn.variant = "warning"
            elif self.is_crawling:
                btn.label = self.i18n.t('crawler.stop_crawl'); btn.variant = "error"
            else:
                btn.label = self.i18n.t('crawler.start_crawl'); btn.variant = "primary"
        except Exception: pass

    def _start_crawl(self) -> None:
        if not self.novel_site:
            self.notify(self.i18n.t('common.cannot_get_site_id'), severity="warning", timeout=2); return
        if self.is_crawling: self._stop_crawl(); return
        try:
            novel_id_input = self.query_one("#fm-novel-id-input", Input)
            ids_input = novel_id_input.value.strip()
            if not ids_input:
                # 输入框为空：进入等待模式，等待浏览器监听自动填入书籍ID后自动开始爬取
                self._waiting_for_id = True
                self._update_crawl_button_state()
                self._update_status_text(self.i18n.t('crawler.waiting_for_id'))
                return
            from urllib.parse import unquote
            novel_ids = [unquote(id.strip()) for id in ids_input.split(',') if id.strip()]
            site_id = self.novel_site.get('id')
            if not site_id:
                self.notify(self.i18n.t('common.cannot_get_site_id'), severity="warning", timeout=2); return

            # ── 智能预检：过滤已爬取成功的ID，直接复用 ──
            cached_ids, uncached_ids = self._precheck_existing_crawls(novel_ids)

            # 账本 + 合并溯源兜底：合并会删除源文件和源历史，
            # 仅靠历史/文件判断会把已合并的来源书重新抓回。
            skipped_ids: List[str] = []
            if self.db_manager:
                try:
                    skipped_ids = self.db_manager.filter_recrawl_novel_ids(site_id, uncached_ids)
                except Exception as e:
                    logger.error(f"查询已爬取书籍ID失败: {e}")
            if skipped_ids:
                skipped_set = set(skipped_ids)
                for cid in skipped_ids:
                    self.app.call_later(self._remove_id_from_input, cid)
                uncached_ids = [nid for nid in uncached_ids if nid not in skipped_set]
                self.notify(
                    self.i18n.t('fill_missing.cached_skip_hint').format(count=len(skipped_ids)),
                    severity="information",
                    timeout=2,
                )

            # 从输入框移除已缓存的ID（避免重复处理）
            for cid in cached_ids:
                self.app.call_later(self._remove_id_from_input, cid)

            if not uncached_ids:
                # 全部已有记录/已合并，直接进入合并阶段或结束等待
                ready_count = len(cached_ids) + len(skipped_ids)
                if ready_count:
                    self._update_status_text(
                        self.i18n.t('fill_missing.all_already_crawled').format(count=ready_count)
                    )
                    self._switch_to_merge_stage()
                else:
                    self.notify(self.i18n.t('crawler.enter_novel_id'), severity="warning", timeout=2)
                return

            proxy_config = {'enabled': False, 'proxy_url': ''}
            try:
                proxy_enabled = self.novel_site.get('proxy_enabled', False)
                if proxy_enabled and self.db_manager:
                    ep = self.db_manager.get_enabled_proxy()
                    if ep:
                        pt = ep.get('type', 'HTTP').lower(); h = ep.get('host', ''); p = ep.get('port', ''); u = ep.get('username', ''); pw = ep.get('password', '')
                        if h and p:
                            proxy_config = {'enabled': True, 'proxy_url': f"{pt}://{u}:{pw}@{h}:{p}" if u and pw else f"{pt}://{h}:{p}"}
            except Exception: pass

            cm = self._get_crawler_manager()
            if not cm:
                self.notify(self.i18n.t('common.start_crawl_failed'), severity="error", timeout=3); return
            self.is_crawling = True
            if not self._crawling_novel_ids:
                self._crawling_novel_ids = list(uncached_ids)
            else:
                self._crawling_novel_ids.extend(uncached_ids)
            task_id = cm.start_crawl_task(site_id, uncached_ids, proxy_config, parser_override=self.parser_override)
            if task_id:
                self.current_task_id = task_id
                self._update_crawl_button_state()
                hint_msg = ""
                if cached_ids:
                    hint_msg = f" | {self.i18n.t('fill_missing.cached_skip_hint').format(count=len(cached_ids))}"
                self._update_status_text(f"{self.i18n.t('crawler.starting_crawl')} ({len(uncached_ids)} {self.i18n.t('crawler.books')}{hint_msg})")
            else:
                self.is_crawling = False
                self.notify(self.i18n.t('common.start_crawl_failed'), severity="error", timeout=3)
        except Exception as e:
            self.is_crawling = False
            logger.error(f"启动爬取失败: {e}")
            self.notify(f"{self.i18n.t('common.start_crawl_failed')}: {e}", severity="error", timeout=3)

    def _stop_crawl(self) -> None:
        try:
            if self._waiting_timer is not None:
                try:
                    self._waiting_timer.stop()
                except Exception:
                    pass
                self._waiting_timer = None
            self._waiting_for_id = False
            if self.current_task_id and self._crawler_manager:
                self._crawler_manager.stop_crawl_task(self.current_task_id)
            self.is_crawling = False; self.current_task_id = None
            self._update_crawl_button_state()
            self.notify(self.i18n.t('common.crawl_stopped'), timeout=2)
        except Exception as e:
            logger.error(f"停止爬取失败: {e}")

    def on_input_changed(self, event: Input.Changed) -> None:
        """输入框内容变化处理：等待模式下，输入框出现书籍ID时自动开始爬取。

        兼容两种来源：
        1. 用户手动输入/粘贴书籍ID
        2. 浏览器监听自动填入书籍ID（会触发 Input.value 变化）
        使用防抖定时器，避免手动逐字符输入时过早触发。
        """
        try:
            if event.input.id != "fm-novel-id-input":
                return
            if not self._waiting_for_id:
                return
            if not (event.value or "").strip():
                return
            # 防抖：重置定时器，停止输入一小段时间后再尝试爬取
            if self._waiting_timer is not None:
                try:
                    self._waiting_timer.stop()
                except Exception:
                    pass
            self._waiting_timer = self.set_timer(2, self._try_start_crawl_from_waiting)
        except Exception as e:
            logger.debug(f"处理输入框变化失败: {e}")

    def _try_start_crawl_from_waiting(self) -> None:
        """等待模式下尝试启动爬取"""
        self._waiting_timer = None
        if not self._waiting_for_id:
            return
        try:
            novel_id_input = self.query_one("#fm-novel-id-input", Input)
            if not (novel_id_input.value or "").strip():
                # 仍无内容，继续等待
                return
            # 退出等待模式并重置爬取状态，以便重新走完整的启动流程
            self._waiting_for_id = False
            self.is_crawling = False
            self._start_crawl()
        except Exception as e:
            logger.debug(f"等待模式启动爬取失败: {e}")

    # ─── 浏览器监听 ─────────────────────────────────────────

    def _init_browser_monitor(self) -> None:
        if not self.novel_site: return
        try:
            from src.utils.browser_tab_monitor import BrowserTabMonitor, BrowserType
            bt_map = {"safari": BrowserType.SAFARI, "brave": BrowserType.BRAVE}
            bt = bt_map.get(self.selected_browser, BrowserType.CHROME)
            self.browser_monitor = BrowserTabMonitor(
                novel_sites=[self.novel_site], on_url_detected=self._on_browser_url_detected,
                headless=False, browser_type=bt,
            )
            self.browser_monitor.selected_window_index = self.selected_window_index  # type: ignore
            self.browser_monitor.on_window_refresh_callback = self._on_window_refresh_from_monitor  # type: ignore
            # 设置“被监听窗口关闭后自动停止”的回调
            self.browser_monitor.on_monitor_stopped = self._on_monitor_auto_stopped  # type: ignore
            # 设置“设定时间内未获取到（新的）书籍ID则自动停止”的回调
            self.browser_monitor.on_idle_timeout = self._on_monitor_idle_timeout  # type: ignore
            self._refresh_window_options()
        except Exception as e:
            logger.error(f"初始化浏览器监听器失败: {e}")
            self.browser_monitor = None

    def _on_browser_url_detected(self, novel_info: Dict[str, Any]) -> None:
        try:
            novel_id = novel_info.get('novel_id', '') if isinstance(novel_info, dict) else str(novel_info)
            url = novel_info.get('url', '') if isinstance(novel_info, dict) else ''
            if novel_id:
                self.app.call_later(self._append_detected_id, novel_id)
            if url and self.browser_monitor:
                try: self.browser_monitor.close_tab(url)
                except Exception: pass
        except Exception as e:
            logger.error(f"URL检测回调失败: {e}")

    def _append_detected_id(self, novel_id: str) -> None:
        try:
            inp = self.query_one("#fm-novel-id-input", Input)
            existing = inp.value.strip()
            parts = [p.strip() for p in existing.split(',')] if existing else []
            if novel_id not in parts:
                inp.value = f"{existing},{novel_id}" if existing else novel_id
                self.notify(f"已添加ID: {novel_id}", timeout=2)

            # 关键修复：处于“等待书籍ID”模式时，监听检测到ID后必须主动触发爬取，
            # 不能仅依赖 Input.Changed 事件（在某些弹窗/隐藏容器内该事件可能不触发，
            # 导致一直卡在等待状态、即使已有ID也不自动爬取）。
            if self._waiting_for_id:
                self.app.call_later(self._try_start_crawl_from_waiting)
        except Exception: pass

    def _on_window_refresh_from_monitor(self) -> None:
        try: self.app.call_from_thread(self._refresh_window_options)
        except Exception: pass

    def _on_monitor_auto_stopped(self, window_id: int) -> None:
        """后台监控线程检测到被监听窗口已关闭并自动停止后，转发到主线程更新UI"""
        try:
            self.app.call_from_thread(self._handle_monitor_auto_stopped, window_id)
        except Exception as e:
            logger.warning(f"转发监听自动停止事件失败: {e}")

    def _handle_monitor_auto_stopped(self, window_id: int) -> None:
        """在主线程中处理“被监听窗口关闭后自动停止监听”的UI更新"""
        try:
            self.browser_monitor_active = False
            self._update_monitor_button_state()
            try:
                self._refresh_window_options()
            except Exception as e:
                logger.warning(f"自动停止后刷新窗口下拉框失败: {e}")
            try:
                msg = self.i18n.t('crawler.window_closed_auto_stop').format(window_id=window_id)
            except Exception:
                msg = f"被监听的窗口(编号 {window_id})已关闭，浏览器监听已自动停止"
            self.notify(msg, timeout=2)
            logger.info(f"被监听窗口(id={window_id})关闭，已自动停止监听并更新UI")
        except Exception as e:
            logger.error(f"处理监听自动停止UI更新失败: {e}")

    def _refresh_window_options(self) -> None:
        try:
            if not self.browser_monitor: return
            windows = self.browser_monitor.get_browser_windows()
            options = [(self.i18n.t('crawler.all_windows'), "all")]
            for w in windows:
                label = f"{self.i18n.t('crawler.window_label')} {w['index']} ({w['tab_count']} {self.i18n.t('crawler.tabs')})"
                if w.get('title'): label += f" - {w['title'][:30]}"
                # 下拉框的值是稳定的窗口 id（而非位置序号），避免窗口关闭/重排后误监听其它窗口
                options.append((label, str(w['id'])))
            self.window_options = windows
            ws = self.query_one("#fm-window-select", Select)
            cv = str(self.selected_window_index) if self.selected_window_index is not None else "all"
            # 标记正在刷新，避免下方程序化修改下拉框值触发 window-select 的
            # change 事件，从而误把已选窗口清空、导致监听器扩大为“所有窗口”
            self._refreshing_windows = True
            try:
                ws.set_options(options)
                if cv == "all" or any(str(w['id']) == cv for w in windows):
                    ws.value = cv
                else:
                    # 选中的窗口已不在最新列表（如被关闭/重排）时，UI 回退到“所有窗口”，
                    # 但保持不变 self.selected_window_index 与监听器，避免监听范围被无意扩大
                    ws.value = "all"
            finally:
                self._refreshing_windows = False
        except Exception as e:
            self._refreshing_windows = False
            logger.error(f"刷新窗口选项失败: {e}")

    def _toggle_browser_monitor(self) -> None:
        try:
            if self.browser_monitor_active: self._stop_browser_monitor()
            else: self._start_browser_monitor()
        except Exception as e:
            logger.error(f"切换监听失败: {e}")

    def _start_browser_monitor(self) -> None:
        try:
            if not self.browser_monitor: self._init_browser_monitor()
            if not self.browser_monitor:
                self.notify(self.i18n.t('crawler.monitor_start_failed'), severity="error", timeout=2); return
            self.browser_monitor.selected_window_index = self.selected_window_index  # type: ignore
            if self.browser_monitor.start_monitoring():
                self.browser_monitor_active = True; self._update_monitor_button_state()
                self.notify(self.i18n.t('crawler.monitor_started'), timeout=2)
            else:
                self.notify(self.i18n.t('crawler.monitor_start_failed'), severity="error", timeout=2)
        except Exception as e:
            logger.error(f"启动监听失败: {e}")
            self.notify(f"启动监听失败: {e}", severity="error", timeout=3)

    def _stop_browser_monitor(self) -> None:
        try:
            if self.browser_monitor: self.browser_monitor.stop_monitoring()
            self.browser_monitor_active = False; self._update_monitor_button_state()
            self.notify(self.i18n.t('crawler.monitor_stopped'), timeout=2)
        except Exception as e:
            logger.error(f"停止监听失败: {e}")

    def _on_monitor_idle_timeout(self) -> None:
        """后台监控线程：设定时间内未获取到任何（新的）书籍ID，自动停止监听。"""
        try:
            self.app.call_from_thread(self._handle_monitor_idle_timeout)
        except Exception as e:
            logger.warning(f"转发监听空闲超时事件失败: {e}")

    def _handle_monitor_idle_timeout(self) -> None:
        """在主线程中处理“监听空闲超时自动停止”的UI更新。

        监听线程已自行停止，这里只负责同步UI状态并退出等待模式。
        """
        try:
            self.browser_monitor_active = False
            self._update_monitor_button_state()
            # 退出等待书籍ID模式，并清掉可能挂起的防抖定时器
            if self._waiting_timer is not None:
                try:
                    self._waiting_timer.stop()
                except Exception:
                    pass
                self._waiting_timer = None
            if self._waiting_for_id:
                self._waiting_for_id = False
                self._update_crawl_button_state()
            self.notify(self.i18n.t('crawler.monitor_no_id_timeout_stopped'), severity="warning", timeout=3)
        except Exception as e:
            logger.debug(f"处理监听空闲超时停止失败: {e}")

    def _update_monitor_button_state(self) -> None:
        try:
            btn = self.query_one("#fm-toggle-monitor-btn", Button)
            if self.browser_monitor_active:
                btn.label = self.i18n.t('crawler.stop_monitor'); btn.variant = "error"
            else:
                btn.label = self.i18n.t('common.start_listen'); btn.variant = "success"
        except Exception: pass

    # ─── 执行多组合并（核心逻辑）──────────────────────────

    def get_operation_log(self) -> OperationLog:
        """批次状态唯一入口；支持构造注入，缺省懒加载应用单例（A3/A4）。"""
        if self.operation_log is None:
            self.operation_log = OperationLog.get_instance()
        return self.operation_log

    def _confirm_merge_with_preview(self) -> None:
        """所有补章写操作前统一 push 通用预览弹窗（兑现 P4.8 限制）。"""
        t = self.i18n.t
        target_file = self.target_book.get('file_path', '')
        try:
            new_name = (self.query_one("#fm-new-name-input", Input).value.strip()
                       or self.target_book.get('novel_title', ''))
        except Exception:
            new_name = self.target_book.get('novel_title', '')
        items = [PreviewItem(t('fill_missing.confirm_merge'), target_file,
                             self.target_book.get('novel_title', ''), new_name, "high")]
        for book in self._crawled_books:
            path = book.get('file_path', '')
            if path:
                items.append(PreviewItem(t('fill_missing.confirm_merge'), path,
                                         "源文件", "合并后清理", "medium"))

        def on_confirm(confirmed: Optional[bool]) -> None:
            if confirmed:
                self._execute_merge()

        self.app.push_screen(
            OperationPreviewDialog(t('fill_missing.confirm_merge'), items,
                                   confirm_text=t('common.confirm')),
            callback=on_confirm,
        )


    def _execute_merge(self) -> None:
        """执行多分组合并操作 - 前组/中间组/后组分别处理"""
        # 参数校验
        target_file = self.target_book.get('file_path', '')
        if not target_file or not os.path.exists(target_file):
            self.notify(self.i18n.t('fill_missing.target_file_not_found'), severity="error", timeout=3)
            return

        valid_files = [b for b in self._crawled_books if b.get('file_path') and os.path.exists(b.get('file_path', ''))]
        if not valid_files:
            self.notify(self.i18n.t('fill_missing.no_valid_new_files'), severity="warning", timeout=3)
            return

        # 检查是否有任何分配
        has_any_assignment = any(len(g["books"]) > 0 for g in self._insert_groups.values())
        if not has_any_assignment:
            self.notify(self.i18n.t('fill_missing.no_group_assign'), severity="warning", timeout=3)
            return

        # 校验中间组行号
        middle_group = self._insert_groups[self.GROUP_MIDDLE]
        if middle_group["books"] and middle_group["line"] is None:
            raw = ""
            try:
                line_input = self.query_one("#fm-middle-line-input", Input)
                raw = line_input.value.strip()
            except Exception:
                pass
            if not raw:
                self.notify(self.i18n.t('fill_missing.middle_line_required'), severity="warning", timeout=3)
                return
            try:
                middle_group["line"] = int(raw)
                if middle_group["line"] < 1:
                    middle_group["line"] = 1
            except ValueError:
                self.notify(self.i18n.t('fill_invalid_line_number'), severity="error", timeout=2)
                return

        # 新书名
        name_input = self.query_one("#fm-new-name-input", Input)
        new_name = name_input.value.strip() or self.target_book.get('novel_title', '')

        # 读取目标内容（按行）
        if not self._target_lines:
            with open(target_file, 'r', encoding='utf-8') as f:
                self._target_lines = f.readlines()
        target_lines_raw = self._target_lines[:]

        # P4.9：统一批次日志；operation_id 与回收站 batch_id 对齐（A4）
        log = self.get_operation_log()
        op_id = log.begin(
            "fill_missing", target_count=len(valid_files),
            note=f"补章合并为 {new_name}",
        )
        self._last_operation_id = op_id
        file_report = log.snapshot_files(op_id, [target_file])
        if file_report.missing or file_report.errors:
            reason = "; ".join(list(file_report.missing) + list(file_report.errors))
            log.fail(op_id, fail_count=1, error=f"目标文件快照失败: {reason}")
            self.notify(f"补章快照失败: {reason}", severity="error", timeout=3)
            return
        try:
            history_paths = [target_file] + [bf.get('file_path', '') for bf in valid_files]
            log.snapshot_rows(op_id, "crawl_history", "file_path",
                              [path for path in history_paths if path])
            # P4.11：补章清理会把源 novel_id 记入账本，按站点作用域快照，
            # 撤销时连同新增记账行一起恢复（解除 P4.9 遗留限制）。
            log.snapshot_rows(op_id, "crawled_novel_ids", "site_id",
                              [self.novel_site.get('id', 0)])
        except Exception as snap_err:
            logger.warning(f"补章历史快照失败: {snap_err}")
            log.fail(op_id, fail_count=1, error=str(snap_err))
            return

        # P4.10：覆盖前备份统一由 OperationLog.snapshot_files 负责，
        # 不再创建旁路备份文件；撤销只走 OperationLog.undo。
        separator = "\n\n"

        try:
            # 构建 novel_id -> 文件记录 映射（分组里存的是 novel_id，需按身份定位而非位置索引）
            nid_to_file = {bf.get('novel_id'): bf for bf in valid_files}

            # 构建各组的内容块（indices 实为本组的 novel_id 列表）
            def build_content_block(nids: List[str]) -> str:
                contents = []
                for nid in nids:
                    bf = nid_to_file.get(nid)
                    if not bf:
                        continue
                    try:
                        with open(bf['file_path'], 'r', encoding='utf-8') as f:
                            c = f.read().strip()
                            if c: contents.append(c)
                    except Exception as e:
                        logger.warning(f"读取文件失败 {bf.get('file_path', '')}: {e}")
                return separator.join(contents) if contents else ""

            # 按前→中→后的顺序组装最终内容
            result_parts = []

            # 1. 前置组内容
            front_block = build_content_block(self._insert_groups[self.GROUP_FRONT]["books"])
            if front_block:
                result_parts.append(front_block)

            # 2. 原始内容的分段
            middle_indices = self._insert_groups[self.GROUP_MIDDLE]["books"]
            middle_line = self._insert_groups[self.GROUP_MIDDLE]["line"]

            if middle_indices and middle_line is not None:
                # 有中间组：需要把原内容拆成两段
                split_idx = min(middle_line, len(target_lines_raw))
                before_part = target_lines_raw[:split_idx]
                after_part = target_lines_raw[split_idx:]

                result_parts.extend(before_part) if before_part else None

                # 中间组内容
                middle_block = build_content_block(middle_indices)
                if middle_block:
                    result_parts.append(middle_block)

                result_parts.extend(after_part) if after_part else None
            else:
                # 无中间组，原内容作为整体
                result_parts.extend(target_lines_raw)

            # 3. 后置组内容
            back_block = build_content_block(self._insert_groups[self.GROUP_BACK]["books"])
            if back_block:
                result_parts.append(back_block)

            # 统计信息
            front_count = len(self._insert_groups[self.GROUP_FRONT]["books"])
            mid_count = len(self._insert_groups[self.GROUP_MIDDLE]["books"])
            back_count = len(self._insert_groups[self.GROUP_BACK]["books"])
            total_merged = front_count + mid_count + back_count

            direction_parts = []
            if front_count > 0:
                direction_parts.append(self.i18n.t('fill_missing.dir_front').format(count=front_count))
            if mid_count > 0:
                direction_parts.append(self.i18n.t('fill_missing.dir_middle').format(count=mid_count, line=middle_line or 0))
            if back_count > 0:
                direction_parts.append(self.i18n.t('fill_missing.dir_back').format(count=back_count))
            direction_text = "; ".join(direction_parts)

            # 写入文件：把目标书与补足内容作为整体统一重排（无论新旧格式），再落盘
            combined_text = "".join(result_parts)
            try:
                chapters = split_chapters(combined_text)
                if any(c.get("title") not in ("全文", "未命名章节") for c in chapters):
                    final_text = typeset_body(new_name, chapters=chapters)
                else:
                    final_text = typeset_body(new_name, single_content=combined_text)
            except Exception:
                # 重排异常时退回原拼接内容，保证补缺不中断
                final_text = combined_text
            with open(target_file, 'w', encoding='utf-8') as f:
                f.write(final_text)

            # 更新数据库标题
            self._update_target_book_title(new_name)

            # 收集所有被合并的有效文件（用于清理）— 按 novel_id 身份定位
            merged_valid_files = []
            all_assigned_nids = (self._insert_groups[self.GROUP_FRONT]["books"] +
                                 self._insert_groups[self.GROUP_MIDDLE]["books"] +
                                 self._insert_groups[self.GROUP_BACK]["books"])
            for nid in all_assigned_nids:
                bf = nid_to_file.get(nid)
                if bf:
                    merged_valid_files.append(bf)

            # 清理临时文件和记录
            self._cleanup_crawled_records(merged_valid_files, batch_id=op_id)

            msg = self.i18n.t('fill_missing.merge_success_multi').format(total=total_merged, detail=direction_text, name=new_name)
            self._update_status_text(msg)
            self.notify(msg, severity="success", timeout=5)
            logger.info(f"补足缺失章节合并完成: 前{front_count}+中{mid_count}@L{middle_line}+后{back_count}, 新名={new_name}")
            log.success(op_id, success_count=total_merged)

            self.dismiss({
                "success": True, "action": "merged",
                "groups": {
                    "front": {"count": front_count, "indices": list(self._insert_groups[self.GROUP_FRONT]["books"])},
                    "middle": {"count": mid_count, "line": middle_line, "indices": list(middle_indices)},
                    "back": {"count": back_count, "indices": list(self._insert_groups[self.GROUP_BACK]["books"])},
                },
                "new_name": new_name,
                "merged_files": [f.get('file_path', '') for f in merged_valid_files],
                "operation_id": op_id,
            })

        except Exception as write_err:
            # P4.10：异常恢复同样只走统一快照，不再依赖旁路备份文件
            try:
                restored = log.restore_files(op_id)
                if restored.get("failed"):
                    logger.warning(f"补章失败后恢复原文件不完整: {restored}")
            except Exception as restore_err:
                logger.error(f"补章失败后恢复原文件失败: {restore_err}")
            try:
                log.fail(op_id, fail_count=1, error=str(write_err))
            except Exception as log_err:
                logger.warning(f"记录补章失败状态失败: {log_err}")
            raise write_err

    def _cleanup_crawled_records(self, valid_files: List[Dict[str, Any]],
                               batch_id: Optional[str] = None) -> None:
        """清理新爬取的临时记录和文件"""
        if not self.db_manager:
            return
        for bf in valid_files:
            try:
                file_path = bf.get('file_path', '')
                record_id = bf.get('record_id')
                novel_id = bf.get('novel_id', '')

                # 删除前先记账：历史记录删掉后这个ID就查不到了，
                # 不记账的话下次自动爬取会把它们再爬一遍
                try:
                    self.db_manager.record_crawled_novel_ids(
                        self.novel_site.get('id', 0), [bf]
                    )
                except Exception:
                    pass

                trashed = False
                if file_path:
                    try:
                        trashed = bool(self.db_manager.delete_book(
                            file_path, cleanup_associated=True,
                            operation="delete", reason="补足缺失后清理源文件",
                            batch_id=batch_id,
                        ))
                    except Exception: pass

                # delete_book 已把文件与记录移入应用回收站；这里仅兜底处理
                # 删除失败的源文件，避免同一批次重复登记回收站条目
                if file_path and not trashed and os.path.exists(file_path):
                    try:
                        from src.core.recycle_bin import recycle_book
                        recycle_book(
                            self.db_manager, file_path, delete_file=True,
                            operation="delete", reason="补足缺失后清理源文件",
                            batch_id=batch_id,
                        )
                    except Exception:
                        pass

                if record_id:
                    try: self.db_manager.delete_crawl_history(record_id)
                    except Exception:
                        pass
                    logger.info(f"已删除爬取历史记录 ID={record_id}")
                elif novel_id:
                    try:
                        history = self.db_manager.get_crawl_history_by_site(self.novel_site.get('id', 0), limit=50)
                        for rec in reversed(history):
                            if str(rec.get('novel_id', '')) == novel_id and rec.get('file_path') == file_path:
                                self.db_manager.delete_crawl_history(rec.get('id'))
                                logger.info(f"已通过ID匹配删除爬取历史记录: {novel_id}")
                                break
                    except Exception: pass

            except Exception as e:
                logger.warning(f"清理临时记录失败: {e}")

    def _update_target_book_title(self, new_title: str) -> None:
        """统一更新目标书名：书库表、爬取历史表以及书库界面缓存。"""
        if not self.db_manager or not new_title: return
        try:
            target_file = self.target_book.get('file_path', '')
            record_id = self.target_book.get('id')
            if record_id:
                self.db_manager.update_crawl_history_full(record_id, novel_title=new_title)
            # 兜底：历史记录缺失或两表路径不一致时，直接按文件路径同步
            self.db_manager.sync_book_title(target_file, new_title, history_id=record_id)

            try:
                bookshelf = getattr(self.app, 'bookshelf', None)
                if bookshelf is not None and hasattr(bookshelf, '_load_books'):
                    bookshelf._load_books()
            except Exception as refresh_err:
                logger.warning(f"刷新书架缓存失败: {refresh_err}")
            try:
                from src.ui.messages import RefreshBookshelfMessage
                self.app.post_message(RefreshBookshelfMessage())
            except Exception as msg_err:
                logger.warning(f"发送书库刷新消息失败: {msg_err}")

            logger.info(f"已同步书籍标题为: {new_title}")
        except Exception as e:
            logger.warning(f"更新书籍标题失败: {e}")

    # ─── 辅助功能 ─────────────────────────────────────────

    def _copy_novel_ids(self) -> None:
        inp = self.query_one("#fm-novel-id-input", Input)
        text = inp.value.strip()
        if not text:
            self.notify(self.i18n.t('crawler.enter_novel_id'), severity="warning", timeout=2); return
        try: import pyperclip; pyperclip.copy(text)
        except ImportError:
            import subprocess, platform
            sys = platform.system()
            cmd = ['pbcopy'] if sys == 'Darwin' else ['xclip', '-selection', 'clipboard']
            try: subprocess.run(cmd, input=text, text=True, check=True)
            except Exception: subprocess.run(['xsel', '--clipboard', '--input'], input=text, text=True, check=True)
        self.notify(self.i18n.t('crawler.copy_ids_success').format(count=len(text.split(','))), timeout=2)

    @staticmethod
    def _copy_text_to_clipboard(text: str) -> bool:
        """将文本复制到系统剪贴板，返回是否成功"""
        try:
            import pyperclip
            pyperclip.copy(text)
            return True
        except ImportError:
            import subprocess, platform
            sys = platform.system()
            cmd = ['pbcopy'] if sys == 'Darwin' else ['xclip', '-selection', 'clipboard']
            try:
                subprocess.run(cmd, input=text, text=True, check=True)
                return True
            except Exception:
                try:
                    subprocess.run(['xsel', '--clipboard', '--input'], input=text, text=True, check=True)
                    return True
                except Exception:
                    return False
        except Exception:
            return False

    def _open_select_books_dialog(self) -> None:
        if not self.novel_site or not self.novel_site.get("selectable_enabled", True): return
        from src.ui.dialogs.select_books_dialog import SelectBooksDialog
        def handle_result(result):
            if result:
                try:
                    inp = self.query_one("#fm-novel-id-input", Input)
                    existing = inp.value.strip()
                    inp.value = f"{existing},{result}" if existing else result
                except Exception: pass
        self.app.push_screen(SelectBooksDialog(self.theme_manager, self.novel_site), handle_result)

    def _update_status_text(self, message: str) -> None:
        try: self.query_one("#fm-status", Label).update(message)
        except Exception: pass

    # ─── 搜索章节 ─────────────────────────────────────────
    def _open_search_chapters(self, raw_title: str) -> None:
        """
        使用网站配置的搜索连接地址，以书名（经智能搜索规范化）为关键词在浏览器中搜索章节。

        - 关键词处理与爬取管理页面的智能搜索一致：使用 normalize_search_keyword 规范化书名。
        - 搜索连接地址中的 {keyword} 占位符会被替换为 URL 编码后的关键词。
        - 若网站未配置搜索连接地址，提示"未配置搜索连接"。
        """
        site = self.novel_site or {}
        search_url = (site.get("search_url") or "").strip()
        if not search_url:
            self.notify(self.i18n.t('crawler.search_url_not_configured'), severity="warning", timeout=3)
            return

        if not raw_title:
            self.notify(self.i18n.t('crawler.search_title_empty'), severity="warning", timeout=2)
            return

        # 智能搜索处理：保留完整书名（含内部分隔符），只剥章节/作者/包裹符号
        try:
            from src.utils.book_title_utils import normalize_search_keyword
            keyword = normalize_search_keyword(raw_title)
        except Exception as e:
            logger.debug(f"规范化书名失败，使用原始书名: {e}")
            keyword = raw_title
        if not keyword:
            keyword = raw_title

        from urllib.parse import quote
        encoded = quote(keyword)
        # 若地址包含 {keyword} 占位符则替换；否则直接把编码后的关键词追加到末尾
        if "{keyword}" in search_url:
            url = search_url.replace("{keyword}", encoded)
        else:
            url = search_url + encoded

        try:
            from src.utils.browser_manager import BrowserManager
            success = BrowserManager.open_url(url)
            if success:
                self.notify(
                    self.i18n.t('crawler.search_url_opened', keyword=keyword),
                    severity="information", timeout=3,
                )
            else:
                import webbrowser
                webbrowser.open(url)
                self.notify(
                    self.i18n.t('crawler.search_url_opened', keyword=keyword),
                    timeout=3,
                )
        except Exception as e:
            logger.error(f"打开搜索连接失败: {e}")
            self.notify(
                self.i18n.t('crawler.search_url_open_failed', error=str(e)),
                severity="error", timeout=3,
            )

    # ─── 按钮事件 ───────────────────────────────────────────

    @on(Button.Pressed, "#fm-toggle-crawl-btn")
    def on_toggle_crawl(self):
        if self._waiting_for_id:
            # 等待书籍ID模式下再次点击：取消等待
            self._stop_crawl()
        elif self.is_crawling:
            self._stop_crawl()
        else:
            self._start_crawl()

    @on(Button.Pressed, "#fm-copy-ids-btn")
    def on_copy_ids(self): self._copy_novel_ids()

    @on(Button.Pressed, "#fm-toggle-monitor-btn")
    def on_toggle_monitor(self): self._toggle_browser_monitor()

    @on(Button.Pressed, "#fm-refresh-window-btn")
    def on_refresh_window(self):
        if not self.browser_monitor: self._init_browser_monitor()
        self._refresh_window_options()

    @on(Button.Pressed, "#fm-choose-books-btn")
    def on_choose_books(self): self._open_select_books_dialog()

    @on(Select.Changed, "#fm-browser-select")
    def on_browser_select_changed(self, event: Select.Changed):
        if event.value is not None:
            self.selected_browser = str(event.value)
            if self.browser_monitor and self.browser_monitor_active: self._stop_browser_monitor()
            self._init_browser_monitor()

    @on(Select.Changed, "#fm-window-select")
    def on_window_select_changed(self, event: Select.Changed):
        # 由 _refresh_window_options 程序化刷新触发的次级事件，忽略以免覆盖用户选择
        if getattr(self, '_refreshing_windows', False):
            return
        if event.value is not None and event.value != "all":
            try: self.selected_window_index = int(str(event.value))
            except (ValueError, TypeError): self.selected_window_index = None
        else: self.selected_window_index = None
        if self.browser_monitor: self.browser_monitor.selected_window_index = self.selected_window_index  # type: ignore

    @on(Button.Pressed, "#fm-cancel-btn")
    def on_cancel(self):
        if self.is_crawling: self._stop_crawl()
        if self.browser_monitor_active: self._stop_browser_monitor()
        self.dismiss({"success": False, "action": "cancel", "crawled_ids": self._crawling_novel_ids})

    @on(Button.Pressed, "#fm-smart-title-btn")
    def on_smart_title_btn(self):
        """智能标题按钮：根据目标书籍与已爬取书籍的书名生成合并标题"""
        if self._apply_smart_title():
            smart_title = self.query_one("#fm-new-name-input", Input).value
            self.notify(
                self.i18n.t('fill_missing.smart_title_applied', title=smart_title),
                severity="information", timeout=3,
            )
        else:
            self.notify(self.i18n.t('merge_detail.smart_title_failed'), severity="warning", timeout=2)

    def _apply_smart_title(self) -> bool:
        """根据目标书籍与已爬取书籍的书名生成并应用合并标题。成功返回 True。

        供手动按钮与「分配完成」自动触发共用。
        """
        try:
            titles = self._collect_titles_for_smart_title()
            if len(titles) < 2:
                return False
            smart_title = SmartTitleUtils.generate_smart_title(titles)
            if not smart_title:
                return False
            name_input = self.query_one("#fm-new-name-input", Input)
            name_input.value = smart_title
            return True
        except Exception as e:
            logger.error(f"智能标题生成失败: {e}")
            return False

    def _collect_titles_for_smart_title(self) -> List[str]:
        """收集用于生成智能标题的书名：目标书籍 + 所有已分配到前/中/后组的书籍。

        只取用户实际选中的分组（基于 novel_id 身份），而非全部候选书籍，
        避免无关候选污染公共前缀/章节范围计算导致书名错误。
        """
        titles: List[str] = []
        target_title = self.target_book.get('novel_title', '') or ''
        if target_title:
            titles.append(target_title)
        selected_nids = set()
        for gkey in (self.GROUP_FRONT, self.GROUP_MIDDLE, self.GROUP_BACK):
            selected_nids.update(self._insert_groups[gkey]["books"])
        if not selected_nids:
            # 尚未分配任何分组时，退化为全部候选（保持旧行为，便于提前预览）
            for b in self._crawled_books:
                t = b.get('title', b.get('novel_title', '')) or ''
                if t:
                    titles.append(t)
            return titles
        nid_to_title = {
            b.get('novel_id'): b.get('title', b.get('novel_title', '')) or ''
            for b in self._crawled_books
        }
        for nid in selected_nids:
            t = nid_to_title.get(nid, '')
            if t:
                titles.append(t)
        return titles

    @on(Button.Pressed, "#fm-clear-title-btn")
    def on_clear_title_btn(self):
        """清空标题按钮：清空合并后的新书名输入框"""
        try:
            name_input = self.query_one("#fm-new-name-input", Input)
            name_input.value = ""
        except Exception as e:
            logger.debug(f"清空书名失败: {e}")

    @on(Button.Pressed, "#fm-confirm-btn")
    def on_confirm_merge(self):
        self._confirm_merge_with_preview()

    # ─── 快捷键 ─────────────────────────────────────────

    def action_cancel(self): self.on_cancel()

    def action_visual_merge(self):
        """快捷键 V: 打开可视化补足缺失章节"""
        if self._stage == "merge":
            self._open_visual_merge()

    @on(Button.Pressed, "#fm-preview-book-btn")
    def on_preview_current_book(self, event: Button.Pressed) -> None:
        """左侧「预览书籍」按钮：预览当前光标所在行的新爬取书籍"""
        event.stop()
        self._preview_current_book()

    def action_preview_current_book(self) -> None:
        """快捷键 v：预览左侧列表当前光标所在行的新爬取书籍"""
        self._preview_current_book()

    def _preview_current_book(self) -> None:
        """预览左侧「新爬取的书籍」列表中当前光标所在行的书籍。

        与书库/爬取管理页一致：统一走 book_view_utils + BookViewDialog，
        metadata 带上文件路径以启用「预览全部 / 查看文件」。
        """
        try:
            table = self.query_one("#fm-books-table", DataTable)
            cursor = table.cursor_row
            if cursor is None or cursor < 0 or cursor >= len(self._crawled_books):
                self.notify(self.i18n.t('common.no_row_selected'), severity="warning", timeout=2)
                return

            book = self._crawled_books[cursor]
            file_path = book.get('file_path') or ''
            if not file_path or not os.path.exists(file_path):
                self.notify(self.i18n.t('common.file_not_exist'), severity="warning", timeout=2)
                return

            # 统一书籍视图：详情 / 预览 / 预览全部 / 查看文件共用一个 widget
            from src.ui.utils.book_view_utils import build_view_data, open_book_view

            data = build_view_data(
                file_path,
                title=book.get('title') or book.get('novel_title') or '',
                metadata={
                    "novel_id": book.get('novel_id'),
                    "crawl_time": book.get('crawl_time'),
                    "file_path": file_path,
                },
            )
            if not data.content.strip():
                self.notify(self.i18n.t('crawler.preview_empty'), severity="information", timeout=2)
                return
            open_book_view(self.app, data, self.theme_manager, "preview")
        except Exception as e:
            logger.error(f"预览当前书籍失败: {e}")
            self.notify(self.i18n.t('common.action_failed'), severity="error", timeout=2)

    def action_search_chapters(self):
        """快捷键 S: 搜索章节（使用网站配置的搜索连接地址）"""
        self._open_search_chapters(self.target_book.get('novel_title', '') or '')

    def action_toggle_crawl(self):
        if self._waiting_for_id:
            # 等待书籍ID模式下再次点击：取消等待
            self._stop_crawl()
        elif self.is_crawling:
            self._stop_crawl()
        else:
            self._start_crawl()

    def action_toggle_monitor(self): self._toggle_browser_monitor()

    def action_copy_title(self) -> None:
        """快捷键 y: 复制当前光标所在行书籍的标题到剪贴板"""
        if self._stage != "merge" or not self._crawled_books:
            self.notify(self.i18n.t('fill_missing.copy_title_no_book'), severity="warning", timeout=2)
            return
        try:
            table = self.query_one("#fm-books-table", DataTable)
            cursor = table.cursor_row
            if cursor is None or cursor < 0 or cursor >= len(self._crawled_books):
                self.notify(self.i18n.t('fill_missing.copy_title_no_book'), severity="warning", timeout=2)
                return
            book = self._crawled_books[cursor]
            title = book.get('title', book.get('novel_title', '')) or ''
            if not title:
                self.notify(self.i18n.t('fill_missing.copy_title_no_book'), severity="warning", timeout=2)
                return
            if self._copy_text_to_clipboard(title):
                self.notify(
                    self.i18n.t('fill_missing.copy_title_success', title=title),
                    severity="information", timeout=2,
                )
            else:
                self.notify(self.i18n.t('fill_missing.copy_title_no_book'), severity="error", timeout=2)
        except Exception as e:
            logger.debug(f"复制书名失败: {e}")
            self.notify(self.i18n.t('fill_missing.copy_title_no_book'), severity="error", timeout=2)
