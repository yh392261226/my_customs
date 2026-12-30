"""
重复书籍对话框，用于显示和选择要删除的重复书籍
"""

import os
from datetime import datetime
from typing import Callable, List, Dict, Any, Optional
from textual.screen import ModalScreen
from textual.app import ComposeResult
from textual.containers import Container, Vertical, Horizontal
from textual.widgets import Header, Footer, Button, Label, DataTable, Input
from textual.coordinate import Coordinate
from textual import on

from src.locales.i18n_manager import get_global_i18n
from src.themes.theme_manager import ThemeManager
from src.utils.book_duplicate_detector import BookDuplicateDetector, DuplicateGroup, DuplicateType
from src.core.book import Book
from src.ui.dialogs.confirm_dialog import ConfirmDialog
from src.ui.dialogs.book_comparison_dialog import BookComparisonDialog
from src.ui.messages import UpdateDuplicateGroupsMessage
from src.utils import dedup_staging
from src.utils.logger import get_logger

logger = get_logger(__name__)


def group_snapshot_key(group: DuplicateGroup) -> frozenset:
    """重复组的稳定标识（纯函数）：组内书籍路径集合，与列表位置无关。"""
    return frozenset(getattr(book, "path", "") for book in getattr(group, "books", ()))


def append_unique_groups(pending: List[DuplicateGroup],
                         displayed: List[DuplicateGroup],
                         new_groups: List[DuplicateGroup]) -> int:
    """把后台新批次去重后缓冲到 ``pending``，绝不修改展示快照。

    Returns:
        实际新增的组数（与当前展示结果或已缓冲批次重复的组会被跳过）。
    """
    seen = {group_snapshot_key(group) for group in displayed}
    seen.update(group_snapshot_key(group) for group in pending)
    added = 0
    for group in new_groups:
        key = group_snapshot_key(group)
        if key in seen:
            continue
        seen.add(key)
        pending.append(group)
        added += 1
    return added


def resolve_group_anchor(groups: List[DuplicateGroup], anchor_key: Optional[frozenset],
                         previous_index: int) -> int:
    """按稳定组 key 找回用户原本停留的组；找不到时退回原索引并夹紧。"""
    if not groups:
        return 0
    if anchor_key is not None:
        for index, group in enumerate(groups):
            if group_snapshot_key(group) == anchor_key:
                return index
    return max(0, min(previous_index, len(groups) - 1))


def resolve_next_pending_group_index(
    groups_before: List[DuplicateGroup],
    groups_after: List[DuplicateGroup],
    skipped_keys: set,
    selected_paths: set,
    previous_index: int,
    anchor_key: Optional[frozenset] = None,
) -> int:
    """删除后定位「已跳过分组之后第一个未跳过、未选中」的分组。

    删除会让后续分组整体前移；若沿用删除前的 current_group_index，就会直接
    跳到靠后的分组，漏掉刚暴露出来的待处理组。这里以稳定组 key 记录删除前
    位置，先求「跳过分界」（已跳过分组中最靠后的原始位置），再在剩余分组中
    取分界之后第一个既未跳过、也没有待删选中项的分组。
    """
    if not groups_after:
        return 0

    pos_by_key = {
        group_snapshot_key(group): i for i, group in enumerate(groups_before)
    }
    skipped_keys = set(skipped_keys or ())
    selected_paths = set(selected_paths or ())

    def is_pending(group) -> bool:
        if group_snapshot_key(group) in skipped_keys:
            return False
        return not any(
            getattr(book, "path", "") in selected_paths
            for book in getattr(group, "books", ())
        )

    skipped_positions = [
        i for i, key in enumerate(pos_by_key) if key in skipped_keys
    ]
    boundary = max(skipped_positions) if skipped_positions else -1

    # 优先：分界之后第一个「未跳过且未选中」的组
    for index, group in enumerate(groups_after):
        if pos_by_key.get(group_snapshot_key(group), -1) > boundary and is_pending(group):
            return index
    # 已处理到队尾时，从头继续找未处理组
    for index, group in enumerate(groups_after):
        if is_pending(group):
            return index
    # 全部剩余组都有选中项时，至少避开已跳过组
    for index, group in enumerate(groups_after):
        key = group_snapshot_key(group)
        if pos_by_key.get(key, -1) > boundary and key not in skipped_keys:
            return index
    return resolve_group_anchor(groups_after, anchor_key, previous_index)


class ClickSelectDataTable(DataTable):
    """单击任意单元格即发出 CellSelected 的 DataTable。

    Textual 默认只有再次点击“当前光标格”才发 CellSelected，导致点击第一列
    复选框时经常看起来没反应。这里在点击了新的单元格时补发一次选择消息。
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._suppress_next_selected_post = False

    def _post_selected_message(self) -> None:
        # Textual 会把基类和子类的 Click 处理器都注册进来，同一次点击
        # 可能走到这里两次；抑制第二次，避免选中状态被来回切换。
        if self._suppress_next_selected_post:
            self._suppress_next_selected_post = False
            return
        super()._post_selected_message()

    async def _on_click(self, event) -> None:
        before = self.cursor_coordinate
        await super()._on_click(event)
        try:
            meta = event.style.meta
            row_index = meta.get("row")
            column_index = meta.get("column")
            if row_index is None or column_index is None:
                return
            if row_index == -1 or column_index == -1 or meta.get("out_of_bounds", False):
                return
            if self.cursor_type != "cell":
                return

            clicked = Coordinate(row_index, column_index)
            if clicked != before:
                # 绕过本类的抑制逻辑，直接补发一次；随后抑制重复的第二次。
                super()._post_selected_message()
            self._suppress_next_selected_post = True
        except Exception:
            pass


class DuplicateBooksDialog(ModalScreen[Dict[str, Any]]):
    """重复书籍对话框（支持取消后台任务）"""
    
    CSS_PATH = "../styles/duplicate_books_dialog.tcss"

    BINDINGS = [
        ("escape", "cancel", get_global_i18n().t('common.cancel')),
        ("space", "toggle_row", get_global_i18n().t('duplicate_books.toggle_row')),
        ("s", "select_current", get_global_i18n().t('duplicate_books.select_current')),
        ("a", "toggle_select_current_page", get_global_i18n().t('duplicate_books.toggle_select_current_page')),
        ("A", "toggle_select_all_pages", get_global_i18n().t('duplicate_books.toggle_select_all_pages')),
        ("v", "preview_current", get_global_i18n().t('common.preview')),
        ("c", "merge_selected", get_global_i18n().t('duplicate_books.merge_selected')),
        ("n", "next_group", get_global_i18n().t('duplicate_books.next_group')),
        ("p", "prev_group", get_global_i18n().t('duplicate_books.prev_group')),
        ("t", "skip_group", get_global_i18n().t('common.skip_group')),
        ("F", "view_file_current", get_global_i18n().t('duplicate_books.view_file_current')),
        ("D", "select_current_group_recommended", get_global_i18n().t('duplicate_books.select_current_group_recommended')),
        ("y", "copy_current_title", get_global_i18n().t('common.copy_title')),
        ("u", "undo_last_delete", get_global_i18n().t('recycle_bin.undo_last')),
        ("ctrl+s", "save_staging", get_global_i18n().t('duplicate_books.staging')),
    ]
    
    def __init__(self, theme_manager: ThemeManager, duplicate_groups: List[DuplicateGroup],
                 current_batch: int = 0, total_batches: int = 1, processing_remaining: bool = False,
                 elapsed_seconds: float = None, staging_state: Optional[Dict[str, Any]] = None,
                 mode: str = "duplicate",
                 regroup_callback: Optional[Callable[[float], List[DuplicateGroup]]] = None,
                 current_threshold: float = 0.6,
                 save_progress_callback: Optional[Callable[
                     [List[DuplicateGroup], float, Dict[str, Any]], bool]] = None):
        """
        初始化重复书籍对话框

        Args:
            theme_manager: 主题管理器
            duplicate_groups: 重复书籍组列表
            current_batch: 当前批次数(0表示初始批次,即哈希值或文件名相同的重复组)
            total_batches: 总批次数
            processing_remaining: 是否还有剩余批次需要处理
            elapsed_seconds: 对比/检测耗时（秒），为 None 时表示未知
            staging_state: 从去重暂存恢复出来的进度（存在时自动恢复到上次位置）
            mode: "duplicate"（内容去重）或 "similar"（相似书名分组）
            regroup_callback: 相似模式下按新阈值重新分组的同步函数，由调用方提供；
                弹窗内部放到后台线程执行，不直接依赖书籍数据源
            current_threshold: 相似模式当前使用的相似度阈值（0-1）
            save_progress_callback: 相似模式的进度落盘回调 (groups, threshold, state)，
                由调用方写入独立快照；不传则相似模式只依赖内存结果
        """
        super().__init__()
        self.theme_manager = theme_manager
        self.mode = mode
        self.duplicate_groups = duplicate_groups
        self.current_threshold = current_threshold
        self._regroup_callback = regroup_callback
        self._save_progress_callback = save_progress_callback
        self._regrouping = False
        self.selected_books: set[str] = set()  # 选中的书籍路径
        self.recommended_selected_books: set[str] = set()  # 推荐选中的书籍路径
        self.skipped_groups: set[frozenset] = set()  # 已跳过组的稳定标识（组内书籍路径集合），避免列表重排导致索引失效
        self.current_group_index = 0  # 当前显示的重复组索引
        self.current_batch = current_batch  # 当前批次数(0表示初始批次)
        self.total_batches = total_batches  # 总批次数
        self.processing_remaining = processing_remaining  # 是否还有剩余批次需要处理
        self.elapsed_seconds: float = elapsed_seconds  # 对比耗时（秒）

        # P4.17：检测期间把「展示快照」与「后台新批次」分离，避免后台回调覆盖人工操作
        self._detection_active = bool(processing_remaining)
        self._pending_batch_groups: List[DuplicateGroup] = []
        self._replace_prompt_open = False
        
        # 【新增】实例级取消标志 - 用于通知后台线程停止
        self._is_cancelled = False

        # 记录所有组中推荐的删除书籍（供「选中推荐」按钮使用）
        for group in duplicate_groups:
            for book in group.recommended_to_delete:
                self.recommended_selected_books.add(book.path)

        # 【误操作防护】不再默认勾选「所有组」的推荐删除项。
        # 过去初始化时直接全选，用户只处理了当前组就点删除，会把后面
        # 大量尚未查看的组按推荐一并删掉。现在只预选打开时看到的第 1 组，
        # 其余组需要用户主动查看并用 D / 「选中推荐」确认。
        self.selected_books = set()
        self._viewed_groups: set[frozenset] = set()
        # 相似书名分组不预设推荐删除，避免把「相似」误当成「重复」而误删
        if duplicate_groups and self.mode != "similar":
            for book in duplicate_groups[0].recommended_to_delete:
                self._select_book(book.path)
            self._viewed_groups.add(self._group_key(duplicate_groups[0]))

        # 最近一次删除所属的回收站批次（用于一键撤销）
        self._last_recycle_batch_id: Optional[str] = None

        # 去重暂存：恢复信息（供 on_mount 提示）与检测是否完成的标记
        self._staging_restored_count = 0
        self._staging_complete = True
        self._staging_saved_at = ""
        if staging_state:
            self._apply_staging_state(staging_state)

    def compose(self) -> ComposeResult:
        """组合对话框界面"""
        t = get_global_i18n().t
        is_similar = self.mode == "similar"
        title_key = "similar_books.title" if is_similar else "duplicate_books.title"
        desc_key = "similar_books.description" if is_similar else "duplicate_books.description"
        desc_args = {
            "groups_count": len(self.duplicate_groups),
            "selected_count": len(self.selected_books),
            "threshold": int(self.current_threshold * 100),
        }

        # 阈值调整行只在「相似模式 + 调用方提供重算回调」时出现
        threshold_row: List[Any] = []
        if is_similar and self._regroup_callback:
            threshold_row = [
                Horizontal(
                    Label(t("similar_books.threshold_label")),
                    Input(
                        value=str(int(self.current_threshold * 100)),
                        id="similar-threshold-input",
                        placeholder="60",
                    ),
                    Label(t("similar_books.threshold_unit")),
                    Button(t("similar_books.regroup"), id="regroup-btn", variant="primary"),
                    Label(t("similar_books.threshold_hint"), id="similar-threshold-hint"),
                    id="similar-threshold-row",
                )
            ]

        # 相似模式不显示空的「对比耗时」行，把高度让给书籍表格
        elapsed_row: List[Any] = []
        if not is_similar:
            elapsed_row = [Label("", id="duplicate-elapsed-info")]

        yield Header()
        yield Container(
            Vertical(
                # 标题和说明
                Label(t(title_key)),
                Label(
                    t(desc_key, **desc_args),
                    id="duplicate-books-description"
                ),

                *threshold_row,

                # 重复组信息
                Label("", id="duplicate-group-info"),

                # 对比耗时信息（相似模式没有这项数据，不渲染以留更多高度给表格）
                *elapsed_row,

                # 书籍对比表格
                ClickSelectDataTable(id="duplicate-books-table"),
                
                # 操作按钮：拆成两行，避免按钮过多时在窄终端里被挤出去
                Horizontal(
                    Button(
                        t("similar_books.save_progress") if is_similar
                        else t("duplicate_books.staging"),
                        id="staging-btn", variant="success",
                    ),
                    Button(get_global_i18n().t("duplicate_books.compare_selected"), id="compare-btn", variant="primary"),
                    Button(get_global_i18n().t("duplicate_books.merge_selected"), id="merge-selected-btn", variant="success"),
                    Button(get_global_i18n().t("duplicate_books.select_recommended"), id="select-recommended-btn", variant="primary"),
                    Button(get_global_i18n().t("common.deselect"), id="deselect-all-btn"),
                    Button(get_global_i18n().t("common.delete_selected"), id="delete-btn", variant="error"),
                    Button(get_global_i18n().t("duplicate_books.next_group"), id="next-group-btn"),
                    Button(get_global_i18n().t("duplicate_books.prev_group"), id="prev-group-btn"),
                    Button(get_global_i18n().t("common.skip_group"), id="skip-group-btn", variant="warning"),
                    Button(get_global_i18n().t("duplicate_books.deselect_before"), id="deselect-before-btn"),
                    Button(get_global_i18n().t("duplicate_books.deselect_after"), id="deselect-after-btn"),
                    Button(get_global_i18n().t("recycle_bin.undo_last"), id="undo-delete-btn"),
                    Button(get_global_i18n().t("common.cancel"), id="cancel-btn"),
                    id="duplicate-books-buttons"
                ),
                Horizontal(
                    
                    id="duplicate-books-buttons-nav"
                ),
                
                # 状态信息
                Label("", id="duplicate-books-status"),
                id="duplicate-books-dialog-container"
            )
        )
        yield Footer()
    
    def on_mount(self) -> None:
        """挂载时的回调"""
        # 应用主题
        self.theme_manager.apply_theme_to_screen(self)
        
        # 延迟初始化数据表，确保DOM完全构建
        self.set_timer(0.5, self._initialize_table)

        # P4.17：检测期间先冻结删除/合并按钮，避免基于半成品快照执行写操作
        self._sync_detection_controls()

        t = get_global_i18n().t
        # 相似模式由书库页统一提示「已恢复上次分组」，这里不重复弹去重暂存文案
        if self._staging_restored_count and self.mode != "similar":
            self.notify(
                t("duplicate_books.staging_restored",
                  count=self._staging_restored_count,
                  index=self.current_group_index + 1,
                  saved_at=self._staging_saved_at),
                timeout=5,
            )
        if not self._staging_complete and self.mode != "similar":
            self.notify(
                t("duplicate_books.staging_incomplete", count=len(self.duplicate_groups)),
                severity="warning",
                timeout=6,
            )

    # ─── 去重暂存 ──────────────────────────────────────────

    def _refresh_description(self) -> None:
        """刷新顶部「找到 N 组 / 已选 N 本」说明"""
        try:
            t = get_global_i18n().t
            key = ("similar_books.description" if self.mode == "similar"
                   else "duplicate_books.description")
            self.query_one("#duplicate-books-description", Label).update(
                t(
                    key,
                    groups_count=len(self.duplicate_groups),
                    selected_count=len(self.selected_books),
                    threshold=int(self.current_threshold * 100),
                )
            )
        except Exception as e:
            logger.debug(f"刷新去重描述失败（可忽略）: {e}")

    def _apply_staging_state(self, state: Dict[str, Any]) -> None:
        """套用从暂存恢复的进度，并定位到上次的中断位置"""
        # 先恢复跳过组，再用它过滤历史选中：旧暂存里可能残留「已跳过组」的书籍
        # 选中项（当年全选/恢复时带入），恢复时一并剔除，保证两套状态一致。
        self.skipped_groups = set(state.get("skipped_groups", set()))
        restored_selected = set(state.get("selected_books", set()))
        self.selected_books = {
            p for p in restored_selected if not self._is_path_skipped(p)
        }
        self.recommended_selected_books = set(state.get("recommended_selected_books", set()))
        self._viewed_groups = set(state.get("viewed_groups", set()))
        self.current_batch = int(state.get("current_batch", 0) or 0)
        self.total_batches = int(state.get("total_batches", 1) or 1)
        self.elapsed_seconds = state.get("elapsed_seconds")
        self._staging_restored_count = int(state.get("restored_count", len(self.duplicate_groups)) or 0)
        self._staging_complete = bool(state.get("complete", True))
        self._staging_saved_at = str(state.get("saved_at", ""))
        # 恢复自磁盘，本会话不启动后台检测
        self.processing_remaining = False

        last_index = max(0, min(
            int(state.get("current_group_index", 0) or 0),
            max(len(self.duplicate_groups) - 1, 0),
        ))
        target = last_index
        if self.duplicate_groups and self._group_key(self.duplicate_groups[last_index]) in self.skipped_groups:
            # 上次停留的组已跳过：优先跳到第一个未跳过且未查看的组；
            # 若都已查看过，则退回到第一个未跳过的组
            unprocessed = [
                i for i, g in enumerate(self.duplicate_groups)
                if self._group_key(g) not in self.skipped_groups
                and self._group_key(g) not in self._viewed_groups
            ]
            remaining = [
                i for i, g in enumerate(self.duplicate_groups)
                if self._group_key(g) not in self.skipped_groups
            ]
            target = (unprocessed or remaining or [last_index])[0]
        self.current_group_index = target

    def _staging_processed_count(self) -> int:
        """已查看或已跳过的分组数（用于暂存提示）"""
        keys = {self._group_key(g) for g in self.duplicate_groups}
        return len(keys & (self.skipped_groups | self._viewed_groups))

    def _save_staging_snapshot(self) -> bool:
        """保存检测结果 + 人工选择；没有剩余分组时直接清除暂存"""
        if not self.duplicate_groups:
            dedup_staging.clear_staging()
            return True
        snapshot = dedup_staging.build_snapshot(
            self.duplicate_groups,
            self.selected_books,
            self.recommended_selected_books,
            self.skipped_groups,
            self._viewed_groups,
            self.current_group_index,
            self.current_batch,
            self.total_batches,
            self.processing_remaining,
            self.elapsed_seconds,
        )
        return dedup_staging.save_staging(snapshot)

    def _current_progress(self) -> Dict[str, Any]:
        """当前人工处理进度，供相似模式快照使用。"""
        return {
            "selected_books": set(self.selected_books),
            "recommended_selected_books": set(self.recommended_selected_books),
            "skipped_groups": set(self.skipped_groups),
            "viewed_groups": set(self._viewed_groups),
            "current_group_index": self.current_group_index,
        }

    def _save_similar_progress(self) -> bool:
        """相似模式：写入独立快照，绝不触碰批量去重的暂存文件。"""
        if not self._save_progress_callback:
            return True
        return bool(self._save_progress_callback(
            self.duplicate_groups, self.current_threshold, self._current_progress()
        ))

    def _sync_staging(self, clear: bool = False) -> None:
        """静默同步进度。

        相似模式写独立快照（撤销恢复时不动快照，书库变动会让签名自动失效）；
        去重模式沿用原有的 dedup_staging 行为。
        """
        if self.mode == "similar":
            if not clear:
                self._save_similar_progress()
            return
        if clear:
            dedup_staging.clear_staging()
        else:
            self._save_staging_snapshot()

    def _dismiss_with_sync(self, result: Dict[str, Any], clear: bool = False) -> None:
        """关闭前自动保存进度，避免用户忘了点按钮又要重新扫描一遍"""
        self._sync_staging(clear=clear)
        self.dismiss(result)

    def action_save_staging(self) -> None:
        """ctrl+s / 按钮：立即保存分组结果与人工处理进度"""
        t = get_global_i18n().t
        if self.mode == "similar":
            ok = self._save_similar_progress()
            self.notify(
                t("similar_books.progress_saved",
                  groups_count=len(self.duplicate_groups)) if ok
                else t("duplicate_books.staging_failed"),
                severity="information" if ok else "error", timeout=4,
            )
            return
        if self._save_staging_snapshot():
            self.notify(
                t("duplicate_books.staging_saved",
                  count=len(self.duplicate_groups),
                  processed=self._staging_processed_count()),
                severity="information",
                timeout=4,
            )
        else:
            self.notify(t("duplicate_books.staging_failed"), severity="error", timeout=4)

    @on(Button.Pressed, "#staging-btn")
    def on_staging_pressed(self) -> None:
        self.action_save_staging()

    # ─── 相似模式：阈值调整 ──────────────────────────────────

    @on(Button.Pressed, "#regroup-btn")
    def on_regroup_pressed(self) -> None:
        """按输入的新阈值重新分组。"""
        self._start_regroup()

    def _start_regroup(self) -> None:
        """校验输入并在后台线程重新计算分组，避免阻塞界面。"""
        import asyncio

        t = get_global_i18n().t
        if self._regrouping or not self._regroup_callback:
            return
        try:
            raw = self.query_one("#similar-threshold-input", Input).value.strip()
            percent = float(raw)
        except Exception:
            percent = -1.0
        if not 50.0 <= percent <= 95.0:
            self.notify(t("similar_books.invalid_threshold"), severity="warning")
            return

        threshold = percent / 100.0
        self._regrouping = True
        try:
            button = self.query_one("#regroup-btn", Button)
            button.disabled = True
            button.label = t("similar_books.regrouping")
        except Exception:
            pass
        self.notify(t("similar_books.regroup_computing"), timeout=3)

        async def worker() -> None:
            try:
                groups = await asyncio.to_thread(self._regroup_callback, threshold)
            except Exception as exc:
                logger.error(f"按阈值重新分组失败: {exc}")
                self.notify(str(exc), severity="error")
                groups = None
            self._finish_regroup(groups, threshold)

        self.app.run_worker(
            worker(), name="similar-regroup-worker", exclusive=True,
            group="similar-regroup",
        )

    def _finish_regroup(self, groups: Optional[List[DuplicateGroup]],
                        threshold: float) -> None:
        """后台计算完成后回到主线程，替换组列表并重置状态。"""
        t = get_global_i18n().t
        self._regrouping = False
        # 重算期间用户可能已按 ESC 关闭弹窗，此时不再触碰任何 widget
        if not getattr(self, "is_mounted", True):
            return
        try:
            button = self.query_one("#regroup-btn", Button)
            button.disabled = False
            button.label = t("similar_books.regroup")
        except Exception:
            pass
        if groups is None:
            return
        self._replace_groups(groups, threshold)
        self.notify(
            t("similar_books.regroup_done",
              threshold=int(threshold * 100), groups_count=len(groups)),
            severity="information",
        )

    def _replace_groups(self, new_groups: List[DuplicateGroup],
                        threshold: float) -> None:
        """整体替换分组结果（相似模式重算）：保留人工勾选与当前停留组。

        P4.17：后台重算回调不再清空 ``selected_books`` / ``skipped_groups`` /
        ``_viewed_groups``，也不再强制跳回第 1 组。
        """
        anchor = self._current_anchor()
        previous_index = self.current_group_index
        self.duplicate_groups = new_groups
        self.current_threshold = threshold
        self.recommended_selected_books = set()
        self.current_group_index = resolve_group_anchor(
            new_groups, anchor, previous_index
        )
        try:
            self.query_one("#duplicate-books-table", DataTable).clear()
        except Exception:
            pass
        if not new_groups:
            self.notify(
                get_global_i18n().t("similar_books.no_result"),
                severity="warning",
            )
            self._refresh_description()
            self._update_status()
            self._save_similar_progress()
            return
        for group in new_groups:
            for book in group.recommended_to_delete:
                self.recommended_selected_books.add(book.path)
        self._display_duplicate_group(self.current_group_index, preserve_cursor=False)
        self._refresh_description()
        self._update_status()
        # 阈值变了，旧进度不再适用，立即用新分组写一份干净快照
        self._save_similar_progress()

    def _initialize_table(self) -> None:
        """延迟初始化数据表"""
        try:
            # 尝试使用更基础的方法查找表格
            table = None
            for widget in self.walk_children():
                if hasattr(widget, "id") and widget.id == "duplicate-books-table":
                    table = widget
                    break
            
            if not table:
                logger.error("无法找到DataTable组件")
                self.notify("无法初始化重复书籍对话框", severity="error")
                return
            
            # 清除现有列
            table.clear(columns=True)
            
            # 添加列（选中列固定在第一列，与系统其他 DataTable 保持一致）
            table.add_column(get_global_i18n().t("common.checked"), key="selected", width=5)
            table.add_column(get_global_i18n().t("batch_ops.index"), key="index")
            table.add_column(get_global_i18n().t("common.bookshelf"), key="title")
            table.add_column(get_global_i18n().t("common.author"), key="author")
            table.add_column(get_global_i18n().t("common.size"), key="size")
            table.add_column(get_global_i18n().t("common.crawl_time"), key="crawl_time")
            table.add_column(get_global_i18n().t("common.format"), key="format")
            table.add_column(get_global_i18n().t("duplicate_books.recommended"), key="recommended")
            table.add_column(get_global_i18n().t("common.view_file"), key="view_action")  # 查看文件按钮列
            table.add_column(get_global_i18n().t("common.preview"), key="preview")  # 预览按钮列
            
            # 启用隔行变色效果
            table.zebra_stripes = True
            
            # 设置表格选择模式
            try:
                # 使用列选择模式，以便能够点击特定列（如查看文件按钮）
                table.cursor_type = "cell"
                table.show_cursor = True
            except AttributeError as e:
                logger.warning(f"表格不支持某些选择属性: {e}")
            
            # 如果有重复组，显示当前组（从暂存恢复时是上次停留的组，而不是第一组）
            if self.duplicate_groups:
                self._display_duplicate_group(self.current_group_index)
                self._refresh_description()
            
            # 确保表格获得焦点
            try:
                table.focus()
            except Exception:
                pass
        except Exception as e:
            logger.error(f"初始化数据表失败: {e}")
            self.notify("无法初始化重复书籍对话框", severity="error")
    
    def _display_duplicate_group(self, group_index: int, preserve_cursor: Optional[bool] = None) -> None:
        """显示指定索引的重复组
        
        Args:
            group_index: 组索引
            preserve_cursor: 是否保持原有光标位置；None 表示只在组未切换时保持
                （刷新同一组时保持光标，切换组时回到第一行）
        """
        if not self.duplicate_groups or group_index < 0 or group_index >= len(self.duplicate_groups):
            return
        
        if preserve_cursor is None:
            # 同一组内刷新（如空格切换选中）保持光标；切换到其它组时回到第一行
            preserve_cursor = (group_index == self.current_group_index)
        
        self.current_group_index = group_index
        group = self.duplicate_groups[group_index]
        # 标记为「已查看」，删除确认中会提示尚未查看组的选中项
        self._viewed_groups.add(self._group_key(group))
        
        # 更新组信息
        group_info_label = self.query_one("#duplicate-group-info", Label)
        duplicate_type_text = ""
        if group.duplicate_type == DuplicateType.FILE_NAME:
            duplicate_type_text = get_global_i18n().t("duplicate_books.type_file_name")
        elif group.duplicate_type == DuplicateType.CONTENT_SIMILAR:
            duplicate_type_text = get_global_i18n().t("duplicate_books.type_content_similar", similarity=f"{group.similarity:.1%}")
        elif group.duplicate_type == DuplicateType.HASH_IDENTICAL:
            duplicate_type_text = get_global_i18n().t("duplicate_books.type_hash_identical")
        elif group.duplicate_type == DuplicateType.CONTENT_SUBSET:
            duplicate_type_text = get_global_i18n().t("duplicate_books.type_content_subset", similarity=f"{group.similarity:.1%}")
        elif getattr(group.duplicate_type, "name", "") == "TITLE_SIMILAR":
            duplicate_type_text = get_global_i18n().t(
                "similar_books.type_title_similar",
                similarity=f"{self.current_threshold:.1%}",
            )
        
        skip_mark = "（已跳过）" if self._group_key(group) in self.skipped_groups else ""
        group_info_label.update(
            get_global_i18n().t(
                "duplicate_books.group_info",
                current_group=group_index + 1,
                total_groups=len(self.duplicate_groups),
                duplicate_type=duplicate_type_text,
                books_count=len(group.books)
            ) + skip_mark
        )
        
        # 更新书籍表格
        table = None
        for widget in self.walk_children():
            if hasattr(widget, "id") and widget.id == "duplicate-books-table":
                table = widget
                break
        
        if not table:
            logger.error("无法找到DataTable组件")
            return
        
        # 记录当前光标位置：下面会清空并重建所有行，光标会被重置到第一行
        cursor = getattr(table, "cursor_coordinate", None)
        prev_cursor_row = getattr(cursor, "row", None)
        prev_cursor_column = getattr(cursor, "column", None)
        
        # 准备所有行数据和选中的键
        rows_data = []
        selected_keys = set()
        
        for i, book in enumerate(group.books):
            # 检查是否为推荐的保留书籍
            is_recommended_keep = book in group.recommended_to_keep
            recommended_text = "保留" if is_recommended_keep else "删除"
            
            # 检查是否被选中（不再强制添加推荐书籍，让用户自由选择）
            is_selected = book.path in self.selected_books
            if is_selected:
                selected_keys.add(book.path)
            
            # 获取文件大小：无大小时显示"未知"，避免出现空白单元格
            size_str = "未知"
            try:
                size = getattr(book, 'size', 0) or getattr(book, 'file_size', 0) or 0
                if size > 0:
                    if size < 1024 * 1024:  # 小于1MB
                        size_str = f"{size / 1024.0:.1f} KB"
                    else:
                        size_str = f"{size / (1024.0 * 1024.0):.1f} MB"
            except Exception:
                size_str = "未知"

            # 爬取/入库时间：add_date 为 ISO 字符串，只显示到日期（哪天爬取到的）
            crawl_time_str = "未知"
            try:
                add_date = getattr(book, 'add_date', None)
                if add_date:
                    if isinstance(add_date, datetime):
                        crawl_time_str = add_date.strftime("%Y-%m-%d")
                    else:
                        crawl_time_str = datetime.fromisoformat(str(add_date)).strftime("%Y-%m-%d")
            except Exception:
                crawl_time_str = "未知"
            
            # 添加查看文件按钮
            view_file_button = f"[{get_global_i18n().t('common.view_file')}]"
            # 添加预览按钮
            preview_button = f"[{get_global_i18n().t('common.preview')}]"
            
            # 准备行数据 - 使用书籍路径作为键
            try:
                rows_data.append(
                    (book.path,  # 键
                    "✓" if is_selected else "□",  # 选中标记（第一列）
                    str(i + 1),
                    book.title,
                    book.author,
                    size_str,
                    crawl_time_str,
                    book.format.upper() if book.format else "",
                    recommended_text,
                    view_file_button,  # 查看文件按钮
                    preview_button)    # 预览按钮
                )
            except Exception as e:
                # 如果出错，跳过这本书
                logger.warning(f"准备行数据时出错: {book.path}, 错误: {e}")
                continue
        
        # 清空表格
        table.clear()
        
        # 直接添加所有行，选中标记已在准备数据时设置
        for row_data in rows_data:
            try:
                # 获取书籍路径
                book_path = row_data[0]
                
                # 添加行，使用书籍路径作为键
                table.add_row(
                    row_data[1],       # 选中标记（第一列）
                    str(row_data[2]),  # 索引
                    row_data[3],       # 书名
                    row_data[4],       # 作者
                    row_data[5],       # 大小
                    row_data[6],       # 爬取时间
                    row_data[7],       # 格式
                    row_data[8],       # 推荐
                    row_data[9],       # 查看文件按钮
                    row_data[10],      # 预览按钮
                    key=book_path      # 使用书籍路径作为键
                )
            except Exception as add_error:
                logger.warning(f"添加行时出错: {add_error}")
                continue
        
        # 恢复光标位置：重建行后光标会被重置到第一行，这里还原到原来的行列
        if preserve_cursor:
            self._restore_table_cursor(table, prev_cursor_row, prev_cursor_column)
        
        # 更新状态信息
        self._update_status()
    
    @staticmethod
    def _restore_table_cursor(table, row: Optional[int], column: Optional[int] = None) -> None:
        """把表格光标恢复到指定行列（行不存在时收敛到最近的有效行）"""
        if row is None:
            return
        try:
            row_count = len(table.rows) if hasattr(table, "rows") else 0
            if row_count <= 0:
                return
            target_row = max(0, min(int(row), row_count - 1))
            move_kwargs = {"row": target_row}
            if column is not None:
                column_count = len(table.columns) if hasattr(table, "columns") else 0
                if column_count > 0:
                    move_kwargs["column"] = max(0, min(int(column), column_count - 1))
            table.move_cursor(**move_kwargs)
        except Exception as e:
            logger.debug(f"恢复表格光标失败（可忽略）: {e}")
    
    @staticmethod
    def _group_key(group) -> frozenset:
        """生成组的稳定标识（复用模块级纯函数）"""
        return group_snapshot_key(group)

    @property
    def detection_in_progress(self) -> bool:
        """检测未结束或替换确认弹窗未回答时，展示快照保持冻结。"""
        return bool(self._detection_active) or bool(self._replace_prompt_open)

    def _current_anchor(self) -> Optional[frozenset]:
        """当前停留组的稳定标识，用于结果变化后重新锚定、不自动跳组。"""
        if 0 <= self.current_group_index < len(self.duplicate_groups):
            return group_snapshot_key(self.duplicate_groups[self.current_group_index])
        return None

    def _sync_detection_controls(self) -> None:
        """按检测状态启用/禁用写操作按钮（按钮尚未挂载时静默跳过）。"""
        locked = self.detection_in_progress
        for selector in ("#delete-btn", "#merge-selected-btn"):
            try:
                self.query_one(selector, Button).disabled = locked
            except Exception:
                pass

    def _block_detection_write(self) -> bool:
        """删除/合并统一前置校验；返回 True 表示已阻止并提示。"""
        if not self.detection_in_progress:
            return False
        self.notify(
            get_global_i18n().t("duplicate_books.detection_in_progress"),
            severity="warning",
        )
        return True

    def _is_path_skipped(self, path: str) -> bool:
        """判断某书籍路径是否属于任一被跳过的组"""
        return any(path in key for key in self.skipped_groups)

    def _unskip_path(self, path: str) -> bool:
        """用户主动选择书籍时，自动取消该书所在组的跳过状态。"""
        for key in list(self.skipped_groups):
            if path in key:
                self.skipped_groups.discard(key)
                return True
        return False

    def _select_book(self, path: str) -> bool:
        """加入选中集合；若该书属于被跳过组，先自动取消该组的跳过状态。

        跳过只是暂时的「暂不处理」，用户在当前组主动勾选 / 全选 / 选中推荐
        即表示改变主意，应允许重新选中，而不是静默拒绝。
        """
        self._unskip_path(path)
        self.selected_books.add(path)
        return True

    def _unselect_book(self, path: str) -> None:
        """从选中集合移除（无副作用，供各处统一调用）"""
        self.selected_books.discard(path)

    def _update_status(self) -> None:
        """更新状态信息"""
        status_label = None
        elapsed_label = None
        for widget in self.walk_children():
            if hasattr(widget, "id") and widget.id == "duplicate-books-status":
                status_label = widget
            elif hasattr(widget, "id") and widget.id == "duplicate-elapsed-info":
                elapsed_label = widget
        
        if not status_label:
            logger.error("无法找到状态标签组件")
            return
        
        # 计算当前组中选中的书籍数量（排除被跳过组的书籍）
        current_group = self.duplicate_groups[self.current_group_index]
        current_group_selected = sum(1 for book in current_group.books if book.path in self.selected_books)

        # 总选中数也排除被跳过组的书籍（用稳定组 key，避免列表重排后索引越界）
        skipped_paths = set()
        for key in self.skipped_groups:
            skipped_paths.update(key)
        total_selected = sum(1 for p in self.selected_books if p not in skipped_paths)

        status_label.update(
            get_global_i18n().t(
                "duplicate_books.status_info",
                total_selected=total_selected,
                current_group_selected=current_group_selected
            )
        )

        # 显示对比耗时
        if elapsed_label is not None:
            if self.elapsed_seconds is not None:
                elapsed_label.update(
                    get_global_i18n().t(
                        "duplicate_books.elapsed_info",
                        seconds=f"{self.elapsed_seconds:.1f}"
                    )
                )
            else:
                elapsed_label.update("")
    
    def action_cancel(self) -> None:
        """取消操作 - 停止后台检测线程并退出"""
        # 【关键】设置取消标志，通知后台线程停止
        self._is_cancelled = True
        DuplicateBooksDialog._cancel_requested = True  # 类级别标志
        
        logger.info("用户按ESC取消去重操作，正在停止后台检测...")
        
        try:
            # 尝试通知父对话框也设置取消标志
            parent_screen = self.app.screen_stack[-2] if len(self.app.screen_stack) > 1 else None
            if hasattr(parent_screen, '_duplicate_cancel_requested'):
                parent_screen._duplicate_cancel_requested = True
        except Exception:
            pass
        
        # 立即关闭对话框（不等待后台线程）；已检测出的分组与选择自动暂存
        self._dismiss_with_sync({"refresh": False, "cancelled": True})
    
    def action_toggle_row(self) -> None:
        """切换当前行选中状态"""
        try:
            table = self.query_one("#duplicate-books-table", DataTable)
            
            # 获取当前光标所在的行
            current_row_index = getattr(getattr(table, "cursor_coordinate", None), "row", None)
            
            # 如果无法确定当前行，显示提示信息
            if current_row_index is None or not (0 <= current_row_index < len(table.rows)):
                self.notify("请先选择一行", severity="warning")
                return
            
            # 获取行键
            row_keys = list(table.rows.keys())
            row_key = row_keys[current_row_index]
            
            # 切换选中状态
            if hasattr(row_key, 'value') and row_key.value:
                book_path = str(row_key.value)
            else:
                book_path = str(row_key)
            
            if book_path in self.selected_books:
                self.selected_books.remove(book_path)
            else:
                self._select_book(book_path)

            # 重新加载表格显示
            self._display_duplicate_group(self.current_group_index)
        except Exception as e:
            logger.error(f"切换当前行选中状态失败: {e}")
    
    def action_select_current(self) -> None:
        """选择当前行"""
        self.action_toggle_row()  # 复用切换行的处理逻辑

    def action_toggle_select_current_page(self) -> None:
        """a键 - 全选/取消全选当前页（当前重复组）
        当前页有任意选中项时取消全选当前页；无任何选中项时全选当前页
        """
        if not self.duplicate_groups or self.current_group_index < 0 \
                or self.current_group_index >= len(self.duplicate_groups):
            return

        current_group = self.duplicate_groups[self.current_group_index]
        current_books = current_group.books
        if not current_books:
            return

        # 当前页有任意选中项则取消全选当前页，否则全选当前页
        has_selected = any(book.path in self.selected_books for book in current_books)
        if has_selected:
            removed = 0
            for book in current_books:
                if book.path in self.selected_books:
                    self.selected_books.discard(book.path)
                    removed += 1
            self.notify(
                get_global_i18n().t(
                    "duplicate_books.deselect_current_page_all",
                    count=removed
                ),
                severity="information"
            )
        else:
            added = 0
            for book in current_books:
                if book.path not in self.selected_books and self._select_book(book.path):
                    added += 1
            self.notify(
                get_global_i18n().t(
                    "duplicate_books.select_current_page_all",
                    count=added
                ),
                severity="information"
            )

        # 重新加载当前组显示
        self._display_duplicate_group(self.current_group_index)

    def action_toggle_select_all_pages(self) -> None:
        """A键 - 全选/取消全选全部页（所有重复组）
        有任意选中项时取消全选（清空所有选择）；无任何选中项时全选所有组
        """
        # 有任意选中项则取消全选（清空所有选择），否则全选所有组
        if self.selected_books:
            total = len(self.selected_books)
            self.selected_books.clear()
            self.notify(
                get_global_i18n().t(
                    "duplicate_books.deselect_all_pages_all",
                    count=total
                ),
                severity="information"
            )
        else:
            all_books = []
            for group in self.duplicate_groups:
                all_books.extend(group.books)

            if not all_books:
                return

            added = 0
            for book in all_books:
                if book.path not in self.selected_books and self._select_book(book.path):
                    added += 1
            self.notify(
                get_global_i18n().t(
                    "duplicate_books.select_all_pages_all",
                    count=added
                ),
                severity="information"
            )

        # 重新加载当前组显示
        self._display_duplicate_group(self.current_group_index)

    def action_preview_current(self) -> None:
        """v键 - 预览当前光标所在行的书籍内容"""
        try:
            table = self.query_one("#duplicate-books-table", DataTable)
            
            # 获取当前光标所在的行
            current_row_index = getattr(getattr(table, "cursor_coordinate", None), "row", None)
            
            if current_row_index is None or not (0 <= current_row_index < len(table.rows)):
                self.notify("请先选择一行", severity="warning")
                return
            
            # 获取行键
            row_keys = list(table.rows.keys())
            row_key = row_keys[current_row_index]
            
            # 获取书籍路径
            if hasattr(row_key, 'value') and row_key.value:
                book_path = str(row_key.value)
            else:
                book_path = str(row_key)
            
            # 获取当前组的书籍对象
            if not self.duplicate_groups or self.current_group_index < 0 or self.current_group_index >= len(self.duplicate_groups):
                return
            
            group = self.duplicate_groups[self.current_group_index]
            book = None
            for b in group.books:
                if b.path == book_path:
                    book = b
                    break
            
            if not book:
                self.notify("未找到对应的书籍", severity="warning")
                return
            
            # 调用预览方法
            self._preview_book(book)
            
        except Exception as e:
            logger.error(f"预览当前行失败: {e}")
            self.notify(f"预览失败: {e}", severity="error")

    def action_view_file_current(self) -> None:
        """F键 - 查看当前光标所在行的书籍文件"""
        try:
            table = self.query_one("#duplicate-books-table", DataTable)

            # 获取当前光标所在的行
            current_row_index = getattr(getattr(table, "cursor_coordinate", None), "row", None)

            if current_row_index is None or not (0 <= current_row_index < len(table.rows)):
                self.notify(get_global_i18n().t("duplicate_books.view_file_no_row"), severity="warning")
                return

            # 获取行键
            row_keys = list(table.rows.keys())
            row_key = row_keys[current_row_index]

            # 获取书籍路径
            if hasattr(row_key, 'value') and row_key.value:
                book_path = str(row_key.value)
            else:
                book_path = str(row_key)

            # 校验路径确实属于当前组（避免越界/错位）
            if not self.duplicate_groups or self.current_group_index < 0 or self.current_group_index >= len(self.duplicate_groups):
                self.notify(get_global_i18n().t("duplicate_books.view_file_no_row"), severity="warning")
                return

            group = self.duplicate_groups[self.current_group_index]
            if not any(b.path == book_path for b in group.books):
                self.notify(get_global_i18n().t("duplicate_books.view_file_no_row"), severity="warning")
                return

            # 在文件管理器中定位该文件
            self._view_file(book_path)

        except Exception as e:
            logger.error(f"查看当前行文件失败: {e}")
            self.notify(f"查看文件失败: {e}", severity="error")

    def action_select_current_group_recommended(self) -> None:
        """D键 - 自动选中当前组中的推荐删除书籍"""
        try:
            if not self.duplicate_groups or self.current_group_index < 0 or self.current_group_index >= len(self.duplicate_groups):
                return

            group = self.duplicate_groups[self.current_group_index]
            recommended_paths = {book.path for book in group.recommended_to_delete}
            keep_paths = {book.path for book in group.recommended_to_keep}
            before = set(self.selected_books)

            # 先把当前组「推荐保留」但已被选中的项去掉，避免误删保留书
            for path in keep_paths:
                self._unselect_book(path)

            if not recommended_paths:
                # 即使没有推荐删除项，也已取消推荐保留项，需刷新显示
                self._display_duplicate_group(self.current_group_index)
                self._update_status()
                self.notify(
                    get_global_i18n().t("duplicate_books.select_recommended_current_group_none"),
                    severity="information",
                )
                return

            # 将当前组推荐删除的书籍加入选中集合（若该组已跳过会自动取消跳过）
            for path in recommended_paths:
                self._select_book(path)

            # 重新加载当前组表格显示（同步勾选状态）并更新统计信息
            self._display_duplicate_group(self.current_group_index)
            self._update_status()

            added = len(set(self.selected_books) - before)
            self.notify(
                get_global_i18n().t(
                    "duplicate_books.select_recommended_current_group",
                    count=added,
                ),
                severity="information",
            )

        except Exception as e:
            logger.error(f"选中当前组推荐失败: {e}")
            self.notify(f"选中推荐失败: {e}", severity="error")

    def action_copy_current_title(self) -> None:
        """y键 - 复制当前光标所在行的书籍标题"""
        try:
            if not self.duplicate_groups or self.current_group_index < 0 or self.current_group_index >= len(self.duplicate_groups):
                return

            table = self.query_one("#duplicate-books-table", DataTable)
            current_row_index = getattr(getattr(table, "cursor_coordinate", None), "row", None)

            if current_row_index is None or not (0 <= current_row_index < len(table.rows)):
                self.notify(get_global_i18n().t("duplicate_books.copy_title_no_row"), severity="warning")
                return

            # 通过行键（书籍路径）在当前组中查找书籍，获取其标题
            row_keys = list(table.rows.keys())
            row_key = row_keys[current_row_index]
            if hasattr(row_key, 'value') and row_key.value:
                book_path = str(row_key.value)
            else:
                book_path = str(row_key)

            group = self.duplicate_groups[self.current_group_index]
            book = next((b for b in group.books if b.path == book_path), None)
            if book is None:
                self.notify(get_global_i18n().t("duplicate_books.copy_title_no_row"), severity="warning")
                return

            title = getattr(book, 'title', '') or ''
            if not title:
                self.notify(get_global_i18n().t("duplicate_books.copy_title_empty"), severity="warning")
                return

            # 复制到剪贴板（优先 pyperclip，回退到系统命令）
            try:
                import pyperclip
                pyperclip.copy(title)
            except ImportError:
                import subprocess
                import platform
                system = platform.system()
                try:
                    if system == 'Darwin':
                        subprocess.run(['pbcopy'], input=title, text=True, check=True)
                    elif system == 'Windows':
                        subprocess.run(['clip'], input=title, text=True, check=True, shell=True)
                    else:
                        try:
                            subprocess.run(['xclip', '-selection', 'clipboard'], input=title, text=True, check=True)
                        except (subprocess.SubprocessError, FileNotFoundError):
                            subprocess.run(['xsel', '--clipboard', '--input'], input=title, text=True, check=True)
                except Exception as copy_error:
                    logger.error(f"复制标题到剪贴板失败: {copy_error}")
                    self.notify(get_global_i18n().t("duplicate_books.copy_title_failed"), severity="error")
                    return

            self.notify(
                get_global_i18n().t("duplicate_books.copy_title_success", title=title),
                severity="information",
            )

        except Exception as e:
            logger.error(f"复制当前行标题失败: {e}")
            self.notify(f"复制标题失败: {e}", severity="error")

    @on(Button.Pressed, "#cancel-btn")
    def on_cancel_pressed(self) -> None:
        """取消按钮按下时的回调（自动暂存当前进度）"""
        self._dismiss_with_sync({"refresh": False})
    
    @on(Button.Pressed, "#next-group-btn")
    def on_next_group_pressed(self) -> None:
        """下一组按钮按下时的回调"""
        if self.current_group_index < len(self.duplicate_groups) - 1:
            self._display_duplicate_group(self.current_group_index + 1)
    
    @on(Button.Pressed, "#prev-group-btn")
    def on_prev_group_pressed(self) -> None:
        """上一组按钮按下时的回调"""
        if self.current_group_index > 0:
            self._display_duplicate_group(self.current_group_index - 1)

    def action_next_group(self) -> None:
        """快捷键 n：下一组"""
        if self.current_group_index < len(self.duplicate_groups) - 1:
            self._display_duplicate_group(self.current_group_index + 1)

    def action_prev_group(self) -> None:
        """快捷键 p：上一组"""
        if self.current_group_index > 0:
            self._display_duplicate_group(self.current_group_index - 1)

    def action_skip_group(self) -> None:
        """快捷键 k：跳过当前组（组内书籍无论是否选中都不删除）"""
        idx = self.current_group_index
        if idx < 0 or idx >= len(self.duplicate_groups):
            return
        group = self.duplicate_groups[idx]
        # 记录跳过用的是稳定组 key（组内书籍路径集合），列表重排后依然有效
        self.skipped_groups.add(self._group_key(group))
        for book in group.books:
            self.selected_books.discard(book.path)
        logger.info(f"跳过重复组 {idx + 1}/{len(self.duplicate_groups)}: {group.books[0].file_name}")
        if self.current_group_index < len(self.duplicate_groups) - 1:
            self._display_duplicate_group(self.current_group_index + 1)
        else:
            self._update_status()
    
    @on(Button.Pressed, "#skip-group-btn")
    def on_skip_group_pressed(self) -> None:
        """跳过按钮回调"""
        self.action_skip_group()

    def _deselect_groups_range(self, before: bool) -> None:
        """取消当前组之前/之后所有组内书籍的选中状态（不含当前组）"""
        if not self.duplicate_groups:
            return
        idx = self.current_group_index
        target_groups = (
            self.duplicate_groups[:idx] if before
            else self.duplicate_groups[idx + 1:]
        )
        paths = {book.path for group in target_groups for book in group.books}
        removed = len(paths & self.selected_books)
        self.selected_books.difference_update(paths)

        # 刷新表格勾选标记、状态栏与顶部说明
        self._display_duplicate_group(self.current_group_index)
        self._refresh_description()

        key = "duplicate_books.deselect_before_result" if before else "duplicate_books.deselect_after_result"
        self.notify(
            get_global_i18n().t(key, groups=len(target_groups), count=removed),
            timeout=3,
        )

    @on(Button.Pressed, "#deselect-before-btn")
    def on_deselect_before_pressed(self) -> None:
        """取消当前组之前所有组的选中状态"""
        self._deselect_groups_range(before=True)

    @on(Button.Pressed, "#deselect-after-btn")
    def on_deselect_after_pressed(self) -> None:
        """取消当前组之后所有组的选中状态"""
        self._deselect_groups_range(before=False)

    @on(Button.Pressed, "#select-recommended-btn")
    def on_select_recommended_pressed(self) -> None:
        """选择推荐按钮按下时的回调"""
        # 清除所有选择（包含已选中的推荐保留项），再只选中推荐删除的书
        self.selected_books.clear()

        # 选择所有推荐的删除书籍（跳过组的书不加入）
        for group in self.duplicate_groups:
            for book in group.recommended_to_delete:
                self._select_book(book.path)

        # 重新加载当前组显示
        self._display_duplicate_group(self.current_group_index)
        self._update_status()
    
    @on(Button.Pressed, "#deselect-all-btn")
    def on_deselect_all_pressed(self) -> None:
        """取消全选按钮按下时的回调"""
        # 清除所有选择
        self.selected_books.clear()
        
        # 重新加载当前组显示
        self._display_duplicate_group(self.current_group_index)
    
    @on(DataTable.RowSelected, "#duplicate-books-table")
    def on_row_selected(self, event: DataTable.RowSelected) -> None:
        """表格行选中时的回调"""
        # 处理行选择事件，但不处理列点击
        # 列点击由CellSelected事件处理
        # 这里只处理空格键等直接触发的行选择事件
        pass
    
    @on(Button.Pressed, "#compare-btn")
    def on_compare_pressed(self) -> None:
        """比较按钮按下时的回调"""
        # 获取选中的书籍
        current_group = self.duplicate_groups[self.current_group_index]
        selected_books = [book for book in current_group.books if book.path in self.selected_books]
        
        if len(selected_books) < 2:
            self.notify(get_global_i18n().t("duplicate_books.compare_need_at_least_two"), severity="warning")
            return
        
        if len(selected_books) > 2:
            self.notify(get_global_i18n().t("duplicate_books.compare_max_two"), severity="warning")
            return
        
        # 显示比较对话框
        comparison_dialog = BookComparisonDialog(self.theme_manager, selected_books[0], selected_books[1])
        self.app.push_screen(comparison_dialog)

    def action_merge_selected(self) -> None:
        """c 键 - 合并选中的重复书籍（可调整顺序、智能识别书名/章节、选择书籍网站）"""
        if self._block_detection_write():
            return
        t = get_global_i18n().t
        if not self.duplicate_groups or self.current_group_index < 0 \
                or self.current_group_index >= len(self.duplicate_groups):
            self.notify(t("duplicate_books.no_books_selected"), severity="warning")
            return

        # 合并以「当前重复组」为单位：把当前组内勾选的书籍按选中顺序交给合并弹窗，
        # 顺序调整 / 智能标题 / 网站选择都在 DedupMergeDialog 中完成。
        group_index = self.current_group_index
        current_group = self.duplicate_groups[group_index]

        # 合并入口保留跳过组兜底校验：选中集合已由各勾选入口保证不含跳过组的书，
        # 这里再做一次过滤，避免历史暂存/异常路径带入被跳过的书籍。
        selected_books = [
            book for book in current_group.books
            if book.path in self.selected_books and not self._is_path_skipped(book.path)
        ]
        if len(selected_books) < 2:
            logger.warning(
                "去重合并选中：当前组 %d/%d 勾选不足 2 本"
                "（组内含 %d 本，组内已勾选 %d 本，全局已勾选 %d 本）",
                group_index + 1, len(self.duplicate_groups), len(current_group.books),
                sum(1 for b in current_group.books if b.path in self.selected_books),
                len(self.selected_books),
            )
            self.notify(t("duplicate_books.merge_need_at_least_two"), severity="warning")
            return

        bookshelf = getattr(self.app, "bookshelf", None)
        db_manager = getattr(bookshelf, "db_manager", None) if bookshelf else None

        from src.ui.dialogs.dedup_merge_dialog import DedupMergeDialog

        def on_merge_result(result: Optional[Dict[str, Any]]) -> None:
            self._after_dedup_merge(result, bookshelf, group_index)

        self.app.push_screen(
            DedupMergeDialog(self.theme_manager, selected_books, db_manager=db_manager),
            on_merge_result,
        )

    @on(Button.Pressed, "#merge-selected-btn")
    def on_merge_selected_pressed(self) -> None:
        self.action_merge_selected()

    def _after_dedup_merge(self, result: Optional[Dict[str, Any]], bookshelf,
                           group_index: int) -> None:
        """合并弹窗返回后：用「合并结果 + 未合并书籍」重建原组，停留在原组继续去重。

        - 若原组还有未参与合并的书籍：它们与刚才合并生成的结果一起留在原组，
          继续按重复书籍处理（重新计算推荐保留/删除），不跳到别组；
        - 若原组书籍全部参与合并：原组只保留合并生成的结果。
        """
        if not result or not result.get("merged"):
            self._display_duplicate_group(self.current_group_index)
            return

        merged_paths: set = set(result.get("merged_paths", set()))
        merged_book: Optional[Book] = result.get("merged_book")
        batch_id = result.get("batch_id")

        # 记录最近一次回收站批次，便于 u 键撤销合并
        if batch_id:
            self._last_recycle_batch_id = batch_id

        # 从选择集合中移除已合并的源书籍
        for path in merged_paths:
            self.selected_books.discard(path)
            self.recommended_selected_books.discard(path)

        # 重建原组：合并结果 + 未参与合并的书籍（保留组内原有顺序位置）
        if 0 <= group_index < len(self.duplicate_groups):
            group = self.duplicate_groups[group_index]
            old_key = self._group_key(group)

            rebuilt_books: List[Book] = []
            inserted_result = merged_book is None
            for book in group.books:
                if book.path in merged_paths:
                    # 被合并的源书：只在第一本的位置放入合并结果一次
                    if not inserted_result:
                        rebuilt_books.append(merged_book)
                        inserted_result = True
                else:
                    rebuilt_books.append(book)
            if not inserted_result:
                rebuilt_books.insert(0, merged_book)

            group.books = rebuilt_books
            # 重新计算推荐保留/删除
            BookDuplicateDetector._recommend_deletion(group)
            if len(rebuilt_books) < 2:
                # 单书组（全部被合并）：只有合并结果，无推荐删除项
                group.recommended_to_keep = list(rebuilt_books)
                group.recommended_to_delete = []
            # 更新稳定标识（组内书籍已变化）
            self._viewed_groups.discard(old_key)
            self._viewed_groups.add(self._group_key(group))
            if old_key in self.skipped_groups:
                self.skipped_groups.discard(old_key)

        # 合并会改变书库，通知上层刷新列表
        try:
            from src.ui.messages import RefreshBookshelfMessage
            if bookshelf is not None:
                bookshelf._load_books()
            self.app.post_message(RefreshBookshelfMessage())
        except Exception as e:
            logger.debug(f"合并后刷新书库失败（可忽略）: {e}")

        # 落盘暂存
        self._sync_staging()

        # 停留在原组继续去重（合并结果与原未合并书籍现已同组）
        target = max(0, min(group_index, len(self.duplicate_groups) - 1))
        self._display_duplicate_group(target, preserve_cursor=True)
        self._refresh_description()
        self.notify(
            get_global_i18n().t("recycle_bin.undo_hint"),
            severity="information",
            timeout=6,
        )

        # 合并后只剩 1 本时，明确告知用户：书籍保留在书库，只是不再作为重复组
        if 0 <= group_index < len(self.duplicate_groups):
            if len(self.duplicate_groups[group_index].books) < 2:
                self.notify(
                    get_global_i18n().t("duplicate_books.merged_single_book"),
                    severity="information",
                    timeout=8,
                )

    @on(Button.Pressed, "#delete-btn")
    def on_delete_pressed(self) -> None:
        """删除按钮按下时的回调"""
        if self._block_detection_write():
            return
        if not self.selected_books:
            self.notify(get_global_i18n().t("duplicate_books.no_books_selected"), severity="warning")
            return
        
        # 删除确认：显式提示「尚未查看的组」以及回收站可撤销，避免误删
        t = get_global_i18n().t
        selected_for_delete = [p for p in self.selected_books if not self._is_path_skipped(p)]
        unreviewed = [
            p for p in selected_for_delete
            if not any(p in key for key in self._viewed_groups)
        ]
        message = t("duplicate_books.delete_confirm_message", count=len(selected_for_delete))
        if unreviewed:
            message += "\n" + t("recycle_bin.delete_unreviewed_warning", count=len(unreviewed))
        message += "\n" + t("recycle_bin.undo_hint")

        confirm_dialog = ConfirmDialog(
            self.theme_manager,
            t("duplicate_books.delete_confirm"),
            message,
        )
        
        def on_confirm(confirmed: bool) -> None:
            if confirmed:
                # 执行删除操作
                self._delete_selected_books()
        
        self.app.push_screen(confirm_dialog, on_confirm)

    def action_undo_last_delete(self) -> None:
        """u 键 - 撤销最近一次批量去重删除（整批恢复）。"""
        t = get_global_i18n().t
        batch_id = self._last_recycle_batch_id
        if not batch_id:
            self.notify(t("recycle_bin.no_undo"), severity="warning")
            return

        def on_confirm(confirmed: Optional[bool]) -> None:
            if not confirmed:
                return
            from src.core.recycle_bin import get_recycle_bin
            from src.ui.messages import RefreshBookshelfMessage

            bookshelf = getattr(self.app, "bookshelf", None)
            result = get_recycle_bin(
                getattr(bookshelf, "db_manager", None) if bookshelf is not None else None
            ).restore_batch(batch_id)
            self._last_recycle_batch_id = None
            try:
                self.app.bookshelf._load_books()
                self.app.post_message(RefreshBookshelfMessage())
            except Exception:
                pass
            self.notify(t("recycle_bin.undo_success", count=result.get("ok", 0)),
                        severity="information")
            # 恢复后原有重复组缓存已失效，清除暂存并关闭对话框让用户重新检测
            self._dismiss_with_sync({"refresh": True, "reopen_deduplicate": True}, clear=True)

        self.app.push_screen(
            ConfirmDialog(
                self.theme_manager,
                t("recycle_bin.undo_confirm"),
                t("recycle_bin.undo_confirm_message"),
            ),
            on_confirm,
        )

    @on(Button.Pressed, "#undo-delete-btn")
    def on_undo_delete_pressed(self) -> None:
        self.action_undo_last_delete()

    def _delete_selected_books(self) -> None:
        """删除选中的书籍（整批进回收站，可一键撤销）"""
        if self._block_detection_write():
            return
        try:
            deleted_count = 0
            failed_count = 0
            
            # 获取书库对象
            bookshelf = getattr(self.app, "bookshelf", None)
            if not bookshelf:
                logger.error("无法获取书库对象")
                self.notify("无法获取书库对象", severity="error")
                return

            # 整次删除共用一个回收站批次，可整体恢复
            from src.core.recycle_bin import OP_DEDUPLICATE, get_recycle_bin
            is_similar = self.mode == "similar"
            batch_id = get_recycle_bin(bookshelf.db_manager).create_batch(
                OP_DEDUPLICATE,
                "相似书名分组删除" if is_similar else "批量去重删除",
            )

            # 记录被删除的书籍路径
            deleted_book_paths = set()

            # 跳过组内的书籍不参与删除（用稳定组 key 判断，避免列表重排后索引越界）
            selected_for_delete = [p for p in self.selected_books if not self._is_path_skipped(p)]

            for book_path in selected_for_delete:
                try:
                    # 文件与数据库记录统一交给回收站处理；
                    # 文件已不存在时也能删掉书库里的残留记录。
                    if bookshelf.remove_book(
                        book_path,
                        delete_file=True,
                        operation=OP_DEDUPLICATE,
                        reason="相似书名分组删除" if is_similar else "重复组推荐删除",
                        batch_id=batch_id,
                    ):
                        deleted_count += 1
                        deleted_book_paths.add(book_path)
                    else:
                        failed_count += 1
                except Exception as e:
                    logger.error(f"删除书籍失败: {book_path}, 错误: {e}")
                    failed_count += 1

            self._last_recycle_batch_id = batch_id if deleted_count else None
            
            # 从选中集合中移除已删除的书籍
            for book_path in deleted_book_paths:
                self.selected_books.discard(book_path)
                self.recommended_selected_books.discard(book_path)
            
            # 识别包含已删除书籍的组
            groups_to_remove = []
            remaining_books_from_deleted_groups = []  # 收集被删除组中剩余的书籍
            
            for i, group in enumerate(self.duplicate_groups):
                has_deleted_book = any(book.path in deleted_book_paths for book in group.books)
                if has_deleted_book:
                    groups_to_remove.append(i)
                    # 收集该组中未被删除的书籍
                    for book in group.books:
                        if book.path not in deleted_book_paths:
                            remaining_books_from_deleted_groups.append(book)
            
            # 【性能优化】删除后处理策略
            # 原问题：删除后会重新执行完整的4级重复检测（非常慢）
            # 优化：只做轻量级的组清理，不重新检测
            
            # 删除前冻结组顺序与稳定标识，供删除后定位下一个待处理组
            groups_before = list(self.duplicate_groups)
            previous_index = self.current_group_index
            anchor_key = self._current_anchor()

            # 从后往前删除，避免索引变化问题
            for i in reversed(groups_to_remove):
                del self.duplicate_groups[i]
            
            # 清理空组和单书组（只保留有效重复组）
            valid_groups = [g for g in self.duplicate_groups if len(g.books) >= 2]
            filtered_single_count = len(self.duplicate_groups) - len(valid_groups)
            self.duplicate_groups = valid_groups

            # 明确告知：被过滤的单书组书籍仍在书库中，没有被删除
            if filtered_single_count > 0:
                self.notify(
                    get_global_i18n().t(
                        "duplicate_books.single_groups_filtered",
                        count=filtered_single_count,
                    ),
                    severity="information",
                    timeout=8,
                )

            logger.info(f"删除完成 | 删除:{deleted_count} 失败:{failed_count} | 剩余重复组:{len(self.duplicate_groups)}")

            if deleted_count:
                self.notify(get_global_i18n().t("recycle_bin.undo_hint"),
                            severity="information", timeout=6)

            # 显示结果
            if failed_count == 0:
                self.notify(
                    get_global_i18n().t("duplicate_books.books_deleted", count=deleted_count),
                    severity="success"
                )
            else:
                self.notify(
                    get_global_i18n().t("duplicate_books.deleted_count", count=deleted_count) +
                    get_global_i18n().t("duplicate_books.some_delete_failed", count=failed_count),
                    severity="warning"
                )
            
            # 删除成功后重新定位：跳到已处理段之后第一个未跳过、未选中的分组；
            # 没有实际删除时按稳定锚点保持原位，避免无操作时乱跳。
            if deleted_count:
                target_index = resolve_next_pending_group_index(
                    groups_before=groups_before,
                    groups_after=self.duplicate_groups,
                    skipped_keys=self.skipped_groups,
                    selected_paths=self.selected_books,
                    previous_index=previous_index,
                    anchor_key=anchor_key,
                )
            else:
                target_index = resolve_group_anchor(
                    self.duplicate_groups, anchor_key, previous_index
                )
            self.current_group_index = target_index

            # 删完一批立即落盘：即使应用中途退出，也能从暂存继续，无需重新检测
            self._sync_staging()

            # 检查是否还有重复组
            if not self.duplicate_groups:
                # 没有重复组了，清除暂存并关闭对话框
                self.notify(get_global_i18n().t("duplicate_books.all_duplicates_processed"), severity="information")
                self._dismiss_with_sync({"refresh": True}, clear=True)
                return

            # 无论后台检测是否仍在继续，只要还有分组就留在弹窗里继续处理，
            # 避免每删一批都要重新执行一次耗时的全量检测
            if 0 <= self.current_group_index < len(self.duplicate_groups):
                self._display_duplicate_group(self.current_group_index)

            self._refresh_description()

            # 如果发现了新的重复组，显示提示
            if remaining_books_from_deleted_groups and any(
                any(book.path in [rb.path for rb in remaining_books_from_deleted_groups] for book in group.books)
                for group in self.duplicate_groups
            ):
                self.notify(
                    "发现新的重复关系，请检查并处理",
                    severity="information"
                )
            
            # 通知用户删除成功但继续处理
            self.notify(
                get_global_i18n().t("duplicate_books.books_deleted_continue_processing", count=deleted_count),
                severity="information"
            )
        except Exception as e:
            logger.error(f"删除书籍失败: {e}")
            self.notify(get_global_i18n().t("duplicate_books.delete_failed"), severity="error")
    
    @on(DataTable.CellSelected, "#duplicate-books-table")
    def on_cell_selected(self, event: DataTable.CellSelected) -> None:
        """表格单元格选中时的回调"""
        # 获取行键和列信息
        try:
            if event.coordinate is None:
                return
                
            # 获取行索引
            row_index = event.coordinate.row
            
            # 获取表格
            table = self.query_one("#duplicate-books-table", DataTable)
            
            # 获取行键
            if row_index < 0 or row_index >= len(table.rows):
                return
                
            row_keys = list(table.rows.keys())
            row_key = row_keys[row_index]
            
            # 行键就是书籍路径本身（add_row 时 key=book.path），
            # 不能按 "_" 切分：真实文件路径里常包含下划线，切分会得到错误路径。
            if hasattr(row_key, 'value') and row_key.value:
                book_path = str(row_key.value)
            else:
                book_path = str(row_key)
            
            # 获取当前组的书籍
            if not self.duplicate_groups or self.current_group_index < 0 or self.current_group_index >= len(self.duplicate_groups):
                return
                
            group = self.duplicate_groups[self.current_group_index]
            book = None
            for b in group.books:
                if b.path == book_path:
                    book = b
                    break
            
            if not book:
                return
            
            # 列行为按 key 判断，避免调整列顺序后索引判断失效；
            # 选中列已移到第一列，view_action / preview / selected 均为带 key 的列。
            column_key = ""
            try:
                column_key = str(event.cell_key.column_key.value)
            except Exception:
                pass
            if not column_key:
                try:
                    columns = getattr(table, "ordered_columns", None) or table.columns
                    key_obj = columns[event.coordinate.column].key
                    column_key = str(getattr(key_obj, "value", key_obj))
                except Exception:
                    column_key = ""

            # 处理查看文件按钮列的点击
            if column_key == "view_action":
                self._view_file(book.path)
                event.stop()
                return

            # 处理预览按钮列的点击
            if column_key == "preview":
                self._preview_book(book)
                event.stop()
                return

            # 处理选中列的点击/回车（第一列）
            if column_key == "selected":
                # 切换选中状态
                if book_path in self.selected_books:
                    self.selected_books.remove(book_path)
                else:
                    self._select_book(book_path)

                # 重新加载表格显示
                self._display_duplicate_group(self.current_group_index)
                event.stop()
                return
                
        except Exception as e:
            logger.error(f"处理单元格选择失败: {e}")
    
    def _view_file(self, book_path: str) -> None:
        """查看书籍文件（统一走 book_view_utils 的文件定位逻辑）。"""
        from src.ui.utils.book_view_utils import reveal_book_file
        reveal_book_file(self, book_path)
    
    def _preview_book(self, book: Book) -> None:
        """预览书籍内容（统一书籍视图，兼具详情 / 查看文件 / 预览全部）。"""
        from src.ui.utils.book_view_utils import build_view_data, open_book_view

        try:
            file_path = book.path
            if not file_path:
                self.notify(get_global_i18n().t("crawler.no_file_path"), severity="warning")
                return
            if not os.path.exists(file_path):
                self.notify(f"{get_global_i18n().t('common.file_not_exist')}: {file_path}", severity="warning")
                return

            data = build_view_data(
                file_path,
                title=book.title,
                metadata={
                    "author": getattr(book, "author", ""),
                    "format": getattr(book, "format", ""),
                    "size": getattr(book, "size", 0),
                    "tags": getattr(book, "tags", ""),
                    "path": getattr(book, "path", ""),
                },
            )
            if not data.content.strip():
                self.notify(get_global_i18n().t("crawler.preview_empty"), severity="information")
                return
            open_book_view(self.app, data, self.theme_manager, "preview")
        except Exception as e:
            logger.error(f"预览书籍失败: {e}")
            self.notify(f"{get_global_i18n().t('crawler.preview_failed')}: {str(e)}", severity="error")
    
    @on(UpdateDuplicateGroupsMessage)
    def on_update_duplicate_groups(self, message: UpdateDuplicateGroupsMessage) -> None:
        """处理更新重复组消息"""
        logger.info(f"收到UpdateDuplicateGroupsMessage消息，批次索引: {message.batch_index}, 组数: {len(message.batch_groups)}")
        self.update_duplicate_groups(
            message.batch_groups,
            message.batch_index,
            message.total_batches,
            message.processing_remaining
        )
    
    def update_duplicate_groups(self, new_groups: List[DuplicateGroup], batch_index: int,
                                total_batches: int, processing_remaining: bool) -> None:
        """接收后台批次结果：检测期间冻结展示快照，完成后询问是否替换。

        Args:
            new_groups: 本批新增的重复组
            batch_index: 批次索引
            total_batches: 总批次数
            processing_remaining: 是否还有剩余批次需要处理
        """
        try:
            t = get_global_i18n().t
            self.current_batch = batch_index + 1
            self.total_batches = total_batches
            self.processing_remaining = processing_remaining
            self._detection_active = bool(processing_remaining)

            # 只缓冲新批次，不 mutate 展示快照，也不改人工勾选 / 当前组
            added = append_unique_groups(
                self._pending_batch_groups, self.duplicate_groups, new_groups
            )

            if processing_remaining:
                self._sync_detection_controls()
                if added:
                    self.notify(t("duplicate_books.pending_batches",
                                  count=len(self._pending_batch_groups)),
                                severity="information")
                try:
                    self.query_one("#duplicate-books-status", Label).update(
                        t("duplicate_books.processing_remaining",
                          batch=self.current_batch, total=self.total_batches)
                    )
                except Exception:
                    pass
                return

            self.notify(t("duplicate_books.all_batches_completed"), severity="information")
            if self._pending_batch_groups and not self._replace_prompt_open:
                self._prompt_replace_results()
            else:
                self._sync_detection_controls()
        except Exception as e:
            logger.error(f"更新重复组失败: {e}")

    def _prompt_replace_results(self) -> None:
        """新批次结果齐备后询问是否替换当前冻结快照（不自动替换、不自动跳组）。"""
        t = get_global_i18n().t
        self._replace_prompt_open = True
        self._sync_detection_controls()

        def on_confirm(confirmed: Optional[bool]) -> None:
            self._replace_prompt_open = False
            if confirmed:
                self._apply_pending_results()
            else:
                self._pending_batch_groups.clear()
                self.notify(t("duplicate_books.replace_results_kept"),
                            severity="information")
            self._sync_detection_controls()

        self.app.push_screen(
            ConfirmDialog(
                self.theme_manager,
                t("duplicate_books.replace_results_confirm"),
                t("duplicate_books.replace_results_message",
                  count=len(self._pending_batch_groups)),
            ),
            on_confirm,
        )

    def _apply_pending_results(self) -> None:
        """把缓冲批次并入展示快照；按稳定组 key 锚定当前组，人工勾选保持不变。"""
        if not self._pending_batch_groups:
            return
        anchor = self._current_anchor()
        previous_index = self.current_group_index
        merged = list(self.duplicate_groups) + list(self._pending_batch_groups)
        self._pending_batch_groups.clear()
        self.duplicate_groups = merged
        for group in merged:
            for book in group.recommended_to_delete:
                self.recommended_selected_books.add(book.path)
        self.current_group_index = resolve_group_anchor(merged, anchor, previous_index)
        try:
            self._display_duplicate_group(self.current_group_index, preserve_cursor=False)
            self._refresh_description()
            self._update_status()
        except Exception as e:
            logger.debug(f"替换结果后刷新界面失败（可忽略）: {e}")