"""
批量操作对话框
"""


import os
import json
import csv
import re
import time
import asyncio
from datetime import datetime, date
from dataclasses import dataclass
from typing import Callable, List, Set, Optional, Dict, Any, Tuple, Sequence
from textual.screen import ModalScreen
from textual.app import ComposeResult
from textual.containers import Container, Vertical, Horizontal, Center
from textual.widgets import Header, Static, Button, Label, Input, Select, Checkbox, Header, Footer
from textual.widgets import DataTable, Log
from textual import on, events
from src.ui.messages import RefreshBookshelfMessage, UpdateDuplicateGroupsMessage
from src.ui.styles.universal_style_isolation import apply_universal_style_isolation, remove_universal_style_isolation

from src.locales.i18n import I18n
from src.locales.i18n_manager import get_global_i18n
from src.themes.theme_manager import ThemeManager
from src.core.bookshelf import (
    Bookshelf, TAG_EDIT_OVERWRITE, TAG_EDIT_APPEND, TAG_EDIT_REMOVE, parse_tag_input,
    METADATA_MATCH_FIELD, METADATA_EDITABLE_FIELDS, METADATA_EXPORT_FIELDS,
    book_metadata_row, metadata_rows_to_csv, parse_metadata_csv,
    metadata_field_text, regex_rename_rows,
)
from src.core.library_filter import UNKNOWN_AUTHORS, LibraryFilter, filter_books
from src.ui.dialogs.confirm_dialog import ConfirmDialog
from src.ui.dialogs.operation_preview_dialog import OperationPreviewDialog, PreviewItem
from src.ui.models.book_selection import BookSelectionModel
from src.ui.utils.async_worker_mixin import (
    AsyncWorkerMixin, TERMINAL, call_on_ui_thread,
)
from src.ui.widgets.task_progress_panel import TaskProgressPanel
from src.core.task_service import TaskContext, TaskJob, TaskService, TaskStatus
from src.utils.error_codes import ErrorCode, describe
from src.ui.dialogs.category_picker_dialog import CategoryPickerDialog
from src.ui.dialogs.duplicate_books_dialog import DuplicateBooksDialog
from src.ui.dialogs.dedup_mode_dialog import DedupModeDialog
from src.config.default_config import SUPPORTED_FORMATS
# P4.18：检测入口统一为 V3；旧检测器不再在此导入，模型统一取 V1
from src.utils.book_duplicate_detector import DuplicateGroup
from src.utils import dedup_staging
from src.utils.file_utils import FileUtils
from src.utils.logger import get_logger
from src.utils.string_utils import normalize_match_text
from src.utils.book_title_utils import normalize_book_title
from src.ui.utils.cell_text_utils import category_text, format_categories_for_cell
from src.ui.dialogs.log_viewer_popup import LogViewerPopup  # noqa: F401 兼容旧导入路径

logger = get_logger(__name__)


# 去重结果「先通知 + 5 秒倒数 + 自动弹框」的 App 级调度器（仅对话框模式使用）。
# 关键约束：离开批量页 / 切到任意页面都不停止检测；检测跑完时若结果对话框未打开，
# 先发全局通知，5 秒后再用 app.push_screen 弹框（App 级屏幕栈，与当前页面无关）。
_AUTO_POPUP_DELAY = 5.0
# run_key -> 该轮最新状态（factory/count/on_closed 会被后续批次刷新，确保弹框用最新完整结果）
_auto_popup_pending: Dict[str, Dict[str, Any]] = {}
_auto_popup_lock = __import__("threading").Lock()


def _duplicate_dialog_is_open(app: Any) -> bool:
    """屏幕栈中是否已有去重结果对话框（含任意页面弹出的实例）。"""
    try:
        return any(isinstance(s, DuplicateBooksDialog) for s in app.screen_stack)
    except Exception:
        return False


def schedule_duplicate_result_popup(app: Any, dialog_factory: Callable[[], DuplicateBooksDialog],
                                    group_count: int, dedup_key: str,
                                    on_closed: Optional[Callable[[dict], None]] = None) -> None:
    """结果对话框未打开时：通知 + 5 秒倒数 + 自动弹出去重对话框。

    每批重复组结果回来都会调用一次；dialog 未打开时才调度，已打开则由调用方
    直接走消息更新路径，不通知、不倒数。

    Args:
        app: Textual App 实例（App 级调度，不依赖批量页是否仍在屏幕栈）。
        dialog_factory: 无参可调用，到点后构造 ``DuplicateBooksDialog``；
            通过闭包携带去重结果组与主题，避免引用已 dismiss 的页面控件。
        group_count: 用于通知文案的重复组数量。
        dedup_key: 本轮去重标识，用于防止同一轮重复调度弹框。
        on_closed: 可选的弹窗关闭回调（删除书籍后刷新书库等，需自行做 page 存活判断）。
    """
    if not app or not dialog_factory:
        return
    # 同轮重复调用：只刷新最新结果，不重复通知、不重复倒数弹框。
    # 这样 5 秒倒数窗口内陆续回来的批次都能进入最终弹框，不丢组。
    with _auto_popup_lock:
        state = _auto_popup_pending.get(dedup_key)
        if state is not None:
            state.update(factory=dialog_factory, count=group_count, on_closed=on_closed)
            return
        state = {"factory": dialog_factory, "count": group_count, "on_closed": on_closed}
        _auto_popup_pending[dedup_key] = state

    def notify_pending() -> None:
        try:
            # 倒数期间若结果框已被打开，则不再通知（符合「已开不通知」）
            if _duplicate_dialog_is_open(app):
                return
            with _auto_popup_lock:
                count = state.get("count", group_count)
            app.notify(
                get_global_i18n().t("duplicate_books.auto_popup_pending", count=count),
                severity="information", timeout=_AUTO_POPUP_DELAY,
            )
        except Exception as e:
            logger.debug(f"推送去重自动弹框通知失败（可忽略）: {e}")

    def open_later() -> None:
        try:
            # 倒数期间用户可能已自行打开结果对话框 → 不再重复弹
            if _duplicate_dialog_is_open(app):
                return
            with _auto_popup_lock:
                factory = state.get("factory", dialog_factory)
                callback = state.get("on_closed", on_closed)
            dialog = factory()
            app.push_screen(dialog, callback=callback)
        except Exception as e:
            logger.error(f"自动打出去重结果对话框失败: {e}")
        finally:
            with _auto_popup_lock:
                _auto_popup_pending.pop(dedup_key, None)

    try:
        # 通知走 App 级下一帧；弹框用 App.set_timer 做 5 秒倒数（App 级定时器，
        # 离开批量页 / 切到任意页面都仍然有效，只有 App 退出才销毁）。
        app.call_later(notify_pending)
        app.set_timer(_AUTO_POPUP_DELAY, open_later)
    except Exception as e:
        with _auto_popup_lock:
            _auto_popup_pending.pop(dedup_key, None)
        logger.error(f"调度去重自动弹框失败: {e}")


def batch_preview_items(action: str, targets: Sequence[str], *,
                        before: str = "", after: str = "",
                        risk: str = "low",
                        before_values: Optional[Sequence[str]] = None,
                        after_values: Optional[Sequence[str]] = None) -> List[PreviewItem]:
    """把批量操作的目标路径快照转换成通用预览条目（纯函数，N4 / P4.8）。

    所有写操作共用 ``OperationPreviewDialog``，调用方只需给出差异数据，
    不需要再各自定义预览弹窗或组装表格行。P4.21 起可用 ``before_values`` /
    ``after_values`` 提供与 ``targets`` 等长的逐项差异（正则改名预览）。
    """
    items: List[PreviewItem] = []
    for index, target in enumerate(targets):
        item_before = (str(before_values[index])
                       if before_values is not None and index < len(before_values)
                       else before)
        item_after = (str(after_values[index])
                      if after_values is not None and index < len(after_values)
                      else after)
        items.append(PreviewItem(action, str(target), item_before, item_after, risk))
    return items


@dataclass(frozen=True)
class TagEditRequest:
    """P4.20：标签编辑弹窗的结构化结果（模式 + 已规整标签）。"""

    mode: str
    tags: Tuple[str, ...]


# P4.20：三模式到 core 方法 / 结果文案的单一分发表
TAG_EDIT_METHODS = {
    TAG_EDIT_OVERWRITE: "batch_set_tags",
    TAG_EDIT_APPEND: "batch_add_tags",
    TAG_EDIT_REMOVE: "batch_remove_tags",
}
TAG_EDIT_NOTICE_KEYS = {
    TAG_EDIT_OVERWRITE: "batch_ops.books_tags_updated",
    TAG_EDIT_APPEND: "batch_ops.books_tags_appended",
    TAG_EDIT_REMOVE: "batch_ops.books_tags_removed",
}


def metadata_field_options(t: Callable[..., str]) -> Tuple[Tuple[str, str], ...]:
    """P4.21：可导出字段的固定选项，白名单由 core 单一真源提供。"""
    keys = {
        "path": "batch_ops.metadata_field_path",
        "title": "batch_ops.metadata_field_title",
        "author": "batch_ops.metadata_field_author",
        "tags": "batch_ops.metadata_field_tags",
        "categories": "batch_ops.metadata_field_categories",
    }
    return tuple((t(keys[field]), field) for field in METADATA_EXPORT_FIELDS)


# P4.22：操作类型 → 现有权限键的单一分发表（不新增鉴权机制）
BATCH_DEFAULT_PERMISSION = "bookshelf.batch_ops"
BATCH_PERMISSION_KEYS = {
    "delete_selected": "bookshelf.delete_book",
    "remove_missing": "bookshelf.delete_book",
    "export_metadata": "bookshelf.get_books",
    "merge_selected": "bookshelf.add_book",
    "import_metadata": "bookshelf.batch_ops",
    "regex_rename": "bookshelf.batch_ops",
    "set_tags": "bookshelf.batch_ops",
    "clear_tags": "bookshelf.batch_ops",
    "convert_traditional": "bookshelf.batch_ops",
    "typeset": "bookshelf.batch_ops",
    "set_author": "bookshelf.batch_ops",
    "set_categories": "bookshelf.batch_ops",
    "mark_crawled": "bookshelf.batch_ops",
    "unmark_crawled": "bookshelf.batch_ops",
    "fill_missing": "bookshelf.batch_ops",
}


def batch_permission_key(kind: str) -> str:
    """返回某类批量操作应校验的既有权限键（纯函数）。"""
    return BATCH_PERMISSION_KEYS.get(kind, BATCH_DEFAULT_PERMISSION)



class BatchInputDialog(ModalScreen[Optional[str]]):
    """批量输入对话框；``options`` 改下拉，``mode_options`` 叠加模式单选 + 输入。"""
    
    CSS_PATH = "../styles/batch_input_overrides.tcss"
    
    def __init__(
        self,
        title: str,
        placeholder: str,
        description: str = "",
        options: Optional[List[Tuple[str, str]]] = None,
        default_value: Optional[str] = None,
        mode_options: Optional[List[Tuple[str, str]]] = None,
        default_mode: Optional[str] = None,
    ) -> None:
        super().__init__()
        self.title = title
        self.placeholder = placeholder
        # 保证描述为字符串，避免 None 传入 Label
        self.description = str(description) if description else ""
        self.options = list(options) if options else []
        self.default_value = default_value
        # P4.20：可选的模式单选；提供时与输入框同时展示，返回 TagEditRequest
        self.mode_options = list(mode_options) if mode_options else []
        self.default_mode = default_mode or (self.mode_options[0][1] if self.mode_options else None)
    
    def compose(self) -> ComposeResult:
        """组合对话框界面"""
        # 借鉴旧版本的简洁布局
        with Container(id="batch-input-dialog-container"):
            with Vertical(id="batch-input-dialog"):
                yield Label(str(self.title), id="batch-input-title")
                if self.description and self.description != "":
                    yield Label(str(self.description), id="batch-input-description")
                if self.mode_options:
                    yield Center(
                        Select(
                            options=self.mode_options,
                            value=self.default_mode if self.default_mode is not None else self.mode_options[0][1],
                            allow_blank=False,
                            id="batch-input-mode",
                        )
                    )
                if self.options:
                    yield Center(
                        Select(
                            options=self.options,
                            value=self.default_value if self.default_value is not None else Select.BLANK,
                            id="batch-input-select",
                        )
                    )
                else:
                    yield Center(Input(placeholder=self.placeholder, id="batch-input"))
                with Horizontal(id="batch-input-buttons"):
                    yield Button(get_global_i18n().t("common.ok"), id="ok-btn", variant="primary")
                    yield Button(get_global_i18n().t("common.cancel"), id="cancel-btn")
    
    def on_mount(self) -> None:
        """组件挂载时应用样式隔离"""
        # 借鉴旧版本的样式隔离实现
        apply_universal_style_isolation(self)
        if self.options:
            self.query_one("#batch-input-select", Select).focus()
        else:
            input_widget = self.query_one("#batch-input", Input)
            input_widget.focus()
    
    def _current_value(self) -> Any:
        """普通输入返回字符串；带模式单选时返回结构化 ``TagEditRequest``。"""
        if self.mode_options:
            mode = self.query_one("#batch-input-mode", Select).value
            if mode is None or mode == Select.BLANK:
                mode = self.default_mode or self.mode_options[0][1]
            text_value = self.query_one("#batch-input", Input).value.strip()
            return TagEditRequest(mode=str(mode), tags=tuple(parse_tag_input(text_value)))
        if self.options:
            value = self.query_one("#batch-input-select", Select).value
            if value is None or value == Select.BLANK:
                return None
            return str(value)
        return self.query_one("#batch-input", Input).value.strip()
    
    def on_button_pressed(self, event: Button.Pressed) -> None:
        """按钮按下时的回调"""
        if event.button.id == "ok-btn":
            self.dismiss(self._current_value())
        elif event.button.id == "cancel-btn":
            self.dismiss(None)
    
    @on(Input.Submitted, "#batch-input")
    def on_input_submitted(self) -> None:
        """输入框回车提交（模式弹窗同样带上所选模式）。"""
        self.dismiss(self._current_value())
    
    def on_key(self, event: events.Key) -> None:
        """按键事件处理"""
        if event.key == "escape":
            self.dismiss("")
            event.stop()


# ─── P4.21：导出/导入/正则改名共用的通用表单 ─────────────────────────
BATCH_FORM_TEXT = "text"
BATCH_FORM_CHECKBOXES = "checkboxes"
BATCH_FORM_FILEPICKER = "file_picker"


@dataclass(frozen=True)
class BatchFormField:
    """通用批量表单字段描述（文本输入 / 字段勾选 / 文件选择）。"""

    key: str
    label: str
    kind: str = BATCH_FORM_TEXT
    default: Any = ""
    options: Tuple[Tuple[str, str], ...] = ()
    placeholder: str = ""
    file_extensions: Tuple[str, ...] = ()


def metadata_example_csv() -> str:
    """HOTFIX-UI04：用 P4.21 导出单一真源生成一行 CSV 示例（纯函数）。"""
    return metadata_rows_to_csv(
        [{
            METADATA_MATCH_FIELD: "/path/to/book.txt",
            "title": "New Title",
            "author": "New Author",
            "tags": "tag1,tag2",
            "categories": "cat1,cat2",
        }],
        METADATA_EXPORT_FIELDS,
    )


class BatchFormDialog(ModalScreen[Optional[Dict[str, Any]]]):
    """P4.21：多输入框 + 字段勾选 + 文件选择的可复用弹窗。

    导出字段选择、导入文件路径、正则改名三个流程共用同一表单组件，
    收集结果后统一交给 ``_run_batch`` + ``batch_preview_items``。
    HOTFIX-UI04 起 ``BATCH_FORM_FILEPICKER`` 复用系统 ``FileExplorerScreen``，
    不再要求用户手打绝对路径；``example`` 展示与导出格式同源的 CSV 示例。
    """

    CSS_PATH = "../styles/batch_input_overrides.tcss"

    def __init__(self, title: str, fields: Sequence[BatchFormField],
                 description: str = "", example: str = "",
                 centered: bool = False) -> None:
        super().__init__()
        self.title = title
        self.description = description
        self.example = example
        self.centered = centered
        self.fields = tuple(fields)
        self._picked_paths: Dict[int, str] = {
            index: str(field.default or "")
            for index, field in enumerate(self.fields)
            if field.kind == BATCH_FORM_FILEPICKER
        }

    def compose(self) -> ComposeResult:
        t = get_global_i18n().t
        classes = "batch-form batch-form-centered" if self.centered else "batch-form"
        with Container(id="batch-input-dialog-container", classes="batch-form-container"):
            with Vertical(id="batch-input-dialog", classes=classes):
                yield Label(str(self.title), id="batch-input-title")
                if self.description:
                    yield Label(str(self.description), id="batch-input-description")
                for index, field in enumerate(self.fields):
                    yield Label(field.label, id=f"batch-form-label-{index}")
                    if field.kind == BATCH_FORM_CHECKBOXES:
                        for opt_index, (label, value) in enumerate(field.options):
                            yield Checkbox(
                                label,
                                value=value in tuple(field.default or ()),
                                id=f"batch-form-check-{index}-{opt_index}",
                            )
                    elif field.kind == BATCH_FORM_FILEPICKER:
                        with Horizontal(id=f"batch-form-file-{index}",
                                        classes="batch-form-file-row"):
                            yield Button(t("batch_ops.metadata_browse"),
                                         id=f"batch-form-browse-{index}")
                            yield Static(
                                self._picked_paths.get(index, "") or field.placeholder,
                                id=f"batch-form-path-{index}",
                            )
                    else:
                        input_widget = Input(
                            value=str(field.default or ""),
                            placeholder=field.placeholder,
                            id=f"batch-form-input-{index}",
                        )
                        if self.centered:
                            with Horizontal(classes="batch-form-centered-row"):
                                yield input_widget
                        else:
                            yield input_widget
                if self.example:
                    yield Label(t("batch_ops.metadata_import_example_title"),
                                id="batch-input-example-title")
                    yield Static(self.example, id="batch-input-example")
                with Horizontal(id="batch-input-buttons"):
                    yield Button(t("common.ok"), id="ok-btn", variant="primary")
                    yield Button(t("common.cancel"), id="cancel-btn")

    def on_mount(self) -> None:
        apply_universal_style_isolation(self)
        # 复用 BatchInputDialog 的既有样式命名空间
        self.add_class("batchinput-component")
        inputs = self.query(Input)
        if len(inputs) > 0:
            inputs.first().focus()
        elif any(field.kind == BATCH_FORM_FILEPICKER for field in self.fields):
            try:
                self.query_one("#batch-form-browse-0", Button).focus()
            except Exception:
                pass

    def collect(self) -> Dict[str, Any]:
        """按字段描述收集当前值（纯读取，供 UI 与验证脚本共用）。"""
        result: Dict[str, Any] = {}
        for index, field in enumerate(self.fields):
            if field.kind == BATCH_FORM_CHECKBOXES:
                checked = []
                for opt_index, (_label, value) in enumerate(field.options):
                    widget = self.query_one(
                        f"#batch-form-check-{index}-{opt_index}", Checkbox
                    )
                    if widget.value:
                        checked.append(value)
                result[field.key] = tuple(checked)
            elif field.kind == BATCH_FORM_FILEPICKER:
                result[field.key] = self._picked_paths.get(index, "").strip()
            else:
                result[field.key] = self.query_one(
                    f"#batch-form-input-{index}", Input
                ).value.strip()
        return result

    def _open_file_browser(self, index: int) -> None:
        """复用系统文件浏览器选择文件；结果只写入本字段的路径状态。"""
        t = get_global_i18n().t
        field = self.fields[index]
        extensions = set(field.file_extensions) or {".csv"}

        def on_selected(result: Any) -> None:
            if not result:
                return
            path = result[0] if isinstance(result, list) else result
            if not isinstance(path, str) or not path:
                return
            self._picked_paths[index] = path
            try:
                self.query_one(f"#batch-form-path-{index}", Static).update(path)
            except Exception:
                pass

        try:
            from src.ui.screens.file_explorer_screen import FileExplorerScreen
            app = self.app
            screen = FileExplorerScreen(
                theme_manager=getattr(app, "theme_manager", None),
                bookshelf=getattr(app, "bookshelf", None),
                statistics_manager=getattr(app, "statistics_manager", None),
                selection_mode="file",
                title=t("batch_ops.metadata_import_pick_title"),
                file_extensions=extensions,
                default_diff_mode=False,
            )
            self.app.push_screen(screen, on_selected)
        except Exception as exc:
            logger.warning("打开文件浏览器失败: %s", exc)
            self.notify(t("batch_ops.metadata_pick_failed", error=str(exc)),
                        severity="error")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id or ""
        if button_id.startswith("batch-form-browse-"):
            self._open_file_browser(int(button_id.rsplit("-", 1)[1]))
        elif button_id == "ok-btn":
            self.dismiss(self.collect())
        elif button_id == "cancel-btn":
            self.dismiss(None)

    @on(Input.Submitted)
    def on_input_submitted(self) -> None:
        self.dismiss(self.collect())

    def on_key(self, event: events.Key) -> None:
        if event.key == "escape":
            self.dismiss(None)
            event.stop()


class BatchOpsDialog(AsyncWorkerMixin, ModalScreen[Dict[str, Any]]):
    """批量操作对话框"""
    
    CSS_PATH = "../styles/batch_ops_overrides.tcss"
    BINDINGS = [
        ("space", "toggle_row", get_global_i18n().t('batch_ops.toggle_row')),
        ("n", "next_page", get_global_i18n().t('common.next_page')),
        ("p", "prev_page", get_global_i18n().t('common.prev_page')),
        # ("d", "find_duplicates", get_global_i18n().t('common.batch_dedupe')),
        ("x", "clear_search_params", get_global_i18n().t('common.clear_search')),
        ("f", "open_library_filter", get_global_i18n().t('library_filter.button')),
        ("j", "jump_to", get_global_i18n().t('bookshelf.jump_to')),
        ("L", "view_logs", get_global_i18n().t('common.view_log')),
        ("escape", "cancel", get_global_i18n().t('common.cancel')),
        ("a", "toggle_select_all", get_global_i18n().t('common.toggle_select_all')),
        ("C", "merge_selected", get_global_i18n().t('batch_ops.shortcut_C')),
        ("D", "compare_read", get_global_i18n().t('common.compare_read')),
        ("u", "deduplicate", get_global_i18n().t('common.batch_dedupe')),
        ("ctrl+d", "resume_dedup", get_global_i18n().t('duplicate_books.resume_dedup')),
        ("w", "set_author", get_global_i18n().t('common.set_author')),
        ("t", "set_tags", get_global_i18n().t('common.set_tags')),
        ("ctrl+t", "clear_tags", get_global_i18n().t('common.clear_tags')),
        ("T", "find_similar", get_global_i18n().t('common.shortcut_T')),
        ("c", "convert_traditional", get_global_i18n().t('batch_ops.shortcut_c')),
        ("s", "typeset_books", get_global_i18n().t('batch_ops.shortcut_s')),
        ("r", "delete_selected", get_global_i18n().t('common.delete_selected')),
        ("R", "remove_missing", get_global_i18n().t('batch_ops.shortcut_R')),
        ("v", "preview_book", get_global_i18n().t('common.preview_book')),
        ("F", "view_current_file", get_global_i18n().t('common.view_file')),
        ("y", "copy_title", get_global_i18n().t('common.copy_title')),
        ("z", "merge_mode", get_global_i18n().t('batch_ops.shortcut_z')),
        ("U", "undo_last_operation", get_global_i18n().t('recycle_bin.undo_last')),
        ("H", "open_recycle_bin", get_global_i18n().t('recycle_bin.open')),
    ]
    # 支持的书籍文件扩展名（从配置文件读取）
    SUPPORTED_EXTENSIONS = set(SUPPORTED_FORMATS)
    
    def __init__(self, theme_manager: ThemeManager, bookshelf: Bookshelf,
                 task_service: Optional[TaskService] = None):
        """
        初始化批量操作对话框
        
        Args:
            theme_manager: 主题管理器
            bookshelf: 书架
            task_service: 任务服务；缺省由 AsyncWorkerMixin 懒加载单例
        """
        super().__init__()
        self.i18n = get_global_i18n()
        self.theme_manager = theme_manager
        self.bookshelf = bookshelf
        self.task_service = task_service
        # P4.1：选中状态收敛到 N2 公共模型，翻页/排序只改变可见键，不改变选择集合
        self.selected_books = BookSelectionModel()
        # 执行过会改动书籍数据的操作时置位；弹窗不自动关闭，
        # 等用户主动退出时再把该标志返回给书库页面做一次刷新
        self._needs_refresh = False
        # 是否真的启动了去重检测（用于 ESC 退出时避免误报“停止去重检测”日志）
        self._dedup_detection_active = False
        
        # 分页相关属性
        self._current_page = 1
        self._books_per_page = 10
        self._total_pages = 1
        self._all_books: List[Any] = []
        
        # 搜索相关属性
        self._search_keyword = ""
        self._similar_search_core = ""  # T键同类搜索的核心书名键；非空时走精确匹配
        self._selected_format = "all"
        self._selected_author = "all"
        # 高级筛选条件（无作者、无标签、阅读状态等），由「筛选」对话框设置
        self._library_filter: Optional[LibraryFilter] = None

        # 排序相关属性
        self._sorted_books: List[str] = []  # 存储排序后的书籍路径顺序
        self._sort_column: Optional[str] = None  # 当前排序的列
        self._sort_reverse: bool = True  # 排序方向，True表示倒序

        # 最近一次删除/合并所属的回收站批次，用于一键撤销误操作
        self._last_recycle_batch_id: Optional[str] = None
    
    def compose(self) -> ComposeResult:
        """组合对话框界面"""
        # 动态生成搜索选择框选项
        search_options = [(get_global_i18n().t("common.all_formats"), "all")]
        # 根据SUPPORTED_EXTENSIONS生成格式选项
        for ext in self.SUPPORTED_EXTENSIONS:
            # 去掉点号，转换为大写作为显示名称
            display_name = ext.upper().lstrip('.')
            search_options.append((display_name, ext.lstrip('.')))

        # 使用 Bookshelf 类的 load_author_options 方法加载作者选项
        author_options = self.bookshelf.load_author_options()
        yield Header()
        yield Container(
            Vertical(
                # 标题
                Label(get_global_i18n().t("common.batch_ops"), id="batch-ops-title", classes="section-title"),
                
                # 操作按钮区域
                Horizontal(
                    Button(get_global_i18n().t("common.select_all"), id="toggle-select-all-btn"),
                    Button(get_global_i18n().t("common.invert_select"), id="invert-selection-btn"),
                    Button(get_global_i18n().t("common.move_up"), id="move-up-btn"),
                    Button(get_global_i18n().t("common.move_down"), id="move-down-btn"),
                    Button(get_global_i18n().t("batch_ops.merge"), id="merge-btn", variant="warning"),
                    Button(get_global_i18n().t("common.merge_mode"), id="merge-mode-btn", variant="primary"),
                    Button(get_global_i18n().t("common.compare_read"), id="compare-read-btn", variant="success"),
                    Button(get_global_i18n().t("common.batch_dedupe"), id="find-duplicates-btn", variant="primary"),
                    Button(get_global_i18n().t("common.set_author"), id="set-author-btn", variant="primary"),
                    Button(get_global_i18n().t("common.set_tags"), id="set-tags-btn", variant="primary"),
                    Button(get_global_i18n().t("common.batch_set_categories"), id="set-categories-btn", variant="primary"),
                    Button(get_global_i18n().t("common.clear_tags"), id="clear-tags-btn", variant="warning"),
                    Button(get_global_i18n().t("common.trad_to_simp"), id="convert-traditional-btn", variant="primary"),
                    Button(get_global_i18n().t("batch_ops.shortcut_s"), id="typeset-btn", variant="primary"),
                    Button(get_global_i18n().t("crawler.mark_crawled"), id="mark-crawled-btn", variant="primary"),
                    Button(get_global_i18n().t("crawler.unmark_crawled"), id="unmark-crawled-btn"),
                    Button(get_global_i18n().t("common.delete"), id="delete-btn", variant="error"),
                    Button(get_global_i18n().t("common.clean_invalid_short"), id="remove-missing-btn", variant="error"),
                    Button(get_global_i18n().t("common.export"), id="export-btn"),
                    Button(get_global_i18n().t("batch_ops.metadata_import_btn"), id="import-btn"),
                    Button(get_global_i18n().t("batch_ops.regex_rename_btn"), id="regex-rename-btn"),
                    Button(get_global_i18n().t('common.view_log'), id="view-logs-btn", variant="success"),
                    # Button(get_global_i18n().t("recycle_bin.open"), id="recycle-bin-btn", variant="primary"),
                    Button(get_global_i18n().t("common.cancel"), id="cancel-btn"),
                    id="batch-ops-buttons", classes="btn-row"
                ),

                # 搜索框
                Horizontal(
                    Input(placeholder=get_global_i18n().t("bookshelf.search_placeholder"), id="search-input-field"),
                    Select(
                    options=search_options,
                    value="all",
                    id="search-format-filter",
                    prompt=get_global_i18n().t("common.select_ext_prompt")
                ),
                    Select(
                    options=author_options,
                    value="all",
                    id="search-author-filter",
                    prompt=get_global_i18n().t("bookshelf.select_source")
                ),
                    Button(get_global_i18n().t("common.search"), id="search-btn"),
                    Button(get_global_i18n().t("library_filter.button"), id="filter-btn"),
                    id="batch-ops-search-contain", classes="form-row"
                ),
                
                # 分页信息显示
                Label("", id="batch-ops-page-info"),
                
                # 书籍列表
                DataTable(id="batch-ops-table"),
                
                # 分页导航
                Horizontal(
                    Button("◀◀", id="first-page-btn", classes="pagination-btn"),
                    Button("◀", id="prev-page-btn", classes="pagination-btn"),
                    Label("", id="page-info", classes="page-info"),
                    Button("▶", id="next-page-btn", classes="pagination-btn"),
                    Button("▶▶", id="last-page-btn", classes="pagination-btn"),
                    Button(get_global_i18n().t('bookshelf.jump_to'), id="jump-page-btn", classes="pagination-btn"),
                    id="pagination-bar",
                    classes="pagination-bar"
                ),
                
                # 状态信息
                Label(get_global_i18n().t("batch_ops.status_info"), id="batch-ops-status"),

                # 任务进度（P2.31 试点：复用公共面板）
                TaskProgressPanel(id="batch-task-progress"),
                
                id="batch-ops-container"
            )
        )
        yield Footer()
    
    def on_mount(self) -> None:
        """挂载时的回调"""
        # 应用通用样式隔离
        apply_universal_style_isolation(self)
        
        # 应用主题
        self.theme_manager.apply_theme_to_screen(self)
        
        # 初始化数据表 - 使用正确的列键设置方法
        table = self.query_one("#batch-ops-table", DataTable)
        
        # 清除现有列
        table.clear(columns=True)
        
        # 添加带键的列（选中列固定在第一列）
        table.add_column(get_global_i18n().t("common.selected"), key="selected")
        table.add_column(get_global_i18n().t("batch_ops.index"), key="index")
        table.add_column(get_global_i18n().t("common.bookshelf"), key="title")
        table.add_column(get_global_i18n().t("common.author"), key="author")
        table.add_column(get_global_i18n().t("common.format"), key="format")
        table.add_column(get_global_i18n().t("common.size"), key="size", width=10)
        table.add_column(get_global_i18n().t("common.crawl_time"), key="crawl_time")
        table.add_column(get_global_i18n().t("common.tag"), key="tags")
        table.add_column(get_global_i18n().t("common.categories"), key="categories", width=20)
        table.add_column(get_global_i18n().t("common.view_file"), key="view_action")  # 查看文件按钮列
        table.add_column(get_global_i18n().t("common.preview"), key="preview_action")  # 预览按钮列
        
        # 启用隔行变色效果
        table.zebra_stripes = True
        
        # 加载书籍数据
        self._load_books()
        
        # 确保表格获得焦点
        try:
            table.focus()
        except Exception:
            pass

    # ─── 批量去重暂存 ───────────────────────────────────────

    def _run_dedup_detection(self) -> None:
        """启动一次完整（耗时）的重复检测"""
        asyncio.create_task(self._find_duplicate_books())

    def _start_dedup_flow(self) -> None:
        """点击「批量去重」：先让用户选择静默 / 非静默方式。"""
        self.app.push_screen(DedupModeDialog(self.theme_manager), self._on_dedup_mode_selected)

    def _on_dedup_mode_selected(self, mode: Optional[str]) -> None:
        """去重方式选择回调"""
        if not mode:
            return
        if mode == "silent":
            self._start_silent_dedup()
        elif mode == "resume":
            self._resume_dedup_staging()
        else:
            self._continue_dedup_flow()

    def _is_dedup_busy(self) -> bool:
        """是否已有后台去重任务在执行（静默 / 对话框模式任一在跑都算忙）。

        状态提升到 App 级：静默走 IdleAutoDedupManager，对话框模式走 App 上的
        ``_dedup_dialog_detection_active`` 标志。两种入口共用本判断，互相视为忙，
        因此离开页面再进来重复点「打开去重窗口」不会重启正在跑的检测；两种形式
        也互不切换——忙就是提示已在执行，不改成另一种形式。
        """
        try:
            from src.core.idle_auto_dedup_manager import (
                is_idle_auto_dedup_running, is_dialog_dedup_running,
            )
            return bool(
                is_idle_auto_dedup_running(self.app)
                or is_dialog_dedup_running(self.app)
            )
        except Exception as e:
            logger.debug(f"查询后台去重状态失败（可忽略）: {e}")
            return False

    def _confirm_overwrite_staging(self, on_confirmed: Callable[[], None]) -> None:
        """存在暂存时先确认覆盖，避免误丢人工进度"""
        t = get_global_i18n().t
        summary = dedup_staging.staging_summary()
        if not summary:
            on_confirmed()
            return

        def on_confirm(confirmed: Optional[bool]) -> None:
            if confirmed:
                dedup_staging.clear_staging()
                on_confirmed()

        self.app.push_screen(
            ConfirmDialog(
                self.theme_manager,
                t("duplicate_books.redetect_confirm_title"),
                t("duplicate_books.redetect_confirm_message",
                  count=summary["count"], saved_at=summary["saved_at"]),
            ),
            on_confirm,
        )

    def _start_silent_dedup(self) -> None:
        """静默去重：后台检测并暂存结果，完成后全局通知一次。"""
        t = get_global_i18n().t
        if self._is_dedup_busy():
            self.notify(t("duplicate_books.auto_dedup_in_progress"), severity="warning")
            return

        def start() -> None:
            try:
                from src.core.idle_auto_dedup_manager import get_idle_auto_dedup_manager
                manager = get_idle_auto_dedup_manager(self.app)
                if manager.start_manual_silent_dedup():
                    self.notify(t("duplicate_books.silent_started"), timeout=4)
                else:
                    self.notify(t("duplicate_books.auto_dedup_in_progress"), severity="warning")
            except Exception as e:
                logger.error(f"启动静默去重失败: {e}")
                self.notify(t("duplicate_books.silent_failed"), severity="error")

        self._confirm_overwrite_staging(start)

    def _continue_dedup_flow(self) -> None:
        """非静默：沿用当前去重检测 + 重复书籍对话框流程。"""
        t = get_global_i18n().t
        if self._is_dedup_busy():
            self.notify(t("duplicate_books.auto_dedup_in_progress"), severity="warning")
            return
        self._confirm_overwrite_staging(self._run_dedup_detection)

    def _resume_dedup_staging(self) -> None:
        """从暂存恢复检测结果与人工进度，跳过耗时的重复检测"""
        t = get_global_i18n().t
        snapshot = dedup_staging.load_staging()
        if not snapshot:
            self.notify(t("duplicate_books.staging_none"), severity="warning", timeout=3)
            return

        # 旧版本曾把「相似书名分组」误写进这份暂存，恢复后会当成重复组处理，
        # 存在误删风险。检测到这种数据直接作废，相似流程会自行迁移到独立快照。
        entries = snapshot.get("groups") or []
        if entries and all(
            str(e.get("duplicate_type") or "") == "TITLE_SIMILAR" for e in entries
        ):
            dedup_staging.clear_staging()
            self.notify(t("duplicate_books.staging_invalid"), severity="warning", timeout=5)
            return

        try:
            groups, state = dedup_staging.restore_snapshot(
                snapshot, self.bookshelf.get_all_books()
            )
        except Exception as e:
            logger.error(f"恢复去重暂存失败: {e}")
            groups, state = [], {}

        if not groups:
            dedup_staging.clear_staging()
            self.notify(t("duplicate_books.staging_invalid"), severity="warning", timeout=5)
            return

        dialog = DuplicateBooksDialog(
            self.theme_manager,
            groups,
            state.get("current_batch", 0),
            state.get("total_batches", 1),
            False,  # 恢复自磁盘，不再启动后台检测
            elapsed_seconds=state.get("elapsed_seconds"),
            staging_state=state,
        )
        self.app.push_screen(dialog, self._on_resumed_dialog_closed)

    def _on_resumed_dialog_closed(self, result: dict) -> None:
        """从暂存恢复的对话框关闭后刷新书籍列表"""
        if not result:
            return
        try:
            self.bookshelf._load_books()
        except Exception as e:
            logger.debug(f"刷新书库缓存失败（可忽略）: {e}")
        try:
            self._load_books()
            self._update_status()
        except Exception as e:
            logger.debug(f"刷新批量操作列表失败（可忽略）: {e}")

    def _load_books(self) -> None:
        """加载书籍数据"""
        # 获取所有书籍
        all_books = self.bookshelf.get_all_books()
        
        # 应用搜索过滤
        filtered_books = self._filter_books(all_books)
        
        # 如果有排序列表，根据排序列表重新排序当前页的书籍
        if self._sorted_books:
            # 按排序列表顺序重排。原实现用 list 做成员检查 + remove，
            # 2.7 万本书时是 O(n²)（上亿次比较），是弹窗打开慢的主因；
            # 这里改用 set 记录剩余路径，整体降为 O(n)。
            book_map = {book.path: book for book in filtered_books}
            remaining_paths = set(book_map)
            sorted_books = []
            for path in self._sorted_books:
                if path in remaining_paths:
                    sorted_books.append(book_map[path])
                    remaining_paths.remove(path)

            sorted_books.extend(
                book for book in filtered_books if book.path in remaining_paths
            )
            filtered_books = sorted_books
        else:
            # 如果没有排序列表，初始化排序列表为当前显示书籍的顺序
            self._sorted_books = [book.path for book in filtered_books]
        
        self._all_books = filtered_books
        
        # 计算总页数
        self._total_pages = max(1, (len(self._all_books) + self._books_per_page - 1) // self._books_per_page)
        self._current_page = min(self._current_page, self._total_pages)
        
        # 计算当前页的书籍范围
        start_index = (self._current_page - 1) * self._books_per_page
        end_index = min(start_index + self._books_per_page, len(self._all_books))
        current_page_books = self._all_books[start_index:end_index]
        
        table = self.query_one("#batch-ops-table", DataTable)
        
        # 保存当前光标位置和选中状态
        old_cursor_row = table.cursor_row if hasattr(table, 'cursor_row') and table.cursor_row is not None else None
        
        # 保存当前焦点路径
        old_focus_path = None
        if old_cursor_row is not None and 0 <= old_cursor_row < len(table.rows):
            row_keys = list(table.rows.keys())
            row_key = row_keys[old_cursor_row]
            if hasattr(row_key, 'value'):
                old_focus_path = str(row_key.value)
            else:
                old_focus_path = str(row_key)
        
        table.clear()
        table._cell_tooltips = {}
        
        # 创建全局排序序号映射
        global_sort_order = {}
        
        # 确保排序列表只包含当前显示的书籍（同样避免 list 成员检查的 O(n²)）
        current_display_paths = [book.path for book in self._all_books]
        current_display_set = set(current_display_paths)
        filtered_sorted_books = [path for path in self._sorted_books if path in current_display_set]

        seen_paths = set(filtered_sorted_books)
        for path in current_display_paths:
            if path not in seen_paths:
                filtered_sorted_books.append(path)
                seen_paths.add(path)
        
        # 写回，避免已过滤掉的书籍路径长期残留在排序列表中
        self._sorted_books = filtered_sorted_books

        # 使用过滤后的排序列表
        if filtered_sorted_books:
            # 使用排序列表中的位置作为序号
            for sort_index, path in enumerate(filtered_sorted_books):
                global_sort_order[path] = sort_index + 1
        else:
            # 如果没有自定义排序，使用原始顺序
            for i, book in enumerate(self._all_books):
                global_sort_order[book.path] = i + 1
        
        for i, book in enumerate(current_page_books):
            # 使用全局排序序号，而不是当前页的位置
            index = global_sort_order.get(book.path, (self._current_page - 1) * self._books_per_page + i + 1)
            
            # 格式化标签显示，直接显示逗号分隔的字符串
            tags_display = book.tags if book.tags else ""

            # 文件大小：优先用数据库里的 file_size，历史数据回退到扫描得到的 size
            size_bytes = self._book_size_bytes(book)
            size_display = FileUtils.format_file_size(size_bytes) if size_bytes else ""

            # 分类：竖线分隔，超长截断；完整内容放入单元格 tooltip
            categories_full = category_text(getattr(book, "categories", []))
            if categories_full:
                table._cell_tooltips[(book.path, "categories")] = categories_full
            categories_display = format_categories_for_cell(categories_full)
            
            # 检查书籍是否已经被选中
            is_selected = book.path in self.selected_books
            selection_marker = "✓" if is_selected else "□"
            
            # 添加查看文件按钮
            view_file_button = f"[{get_global_i18n().t('common.view_file')}]"
            # 添加预览按钮
            preview_button = f"[{get_global_i18n().t('common.preview')}]"

            # 格式化爬取时间显示（优先使用 add_date，即书籍加入书库的爬取时间）
            crawl_time_display = ""
            raw_crawl_time = getattr(book, "add_date", "") or ""
            if raw_crawl_time:
                raw_crawl_time = str(raw_crawl_time)
                if len(raw_crawl_time) >= 16:
                    crawl_time_display = raw_crawl_time[:16].replace("T", " ")
                else:
                    crawl_time_display = raw_crawl_time

            table.add_row(
                selection_marker,  # 根据选中状态显示不同的标记（第一列）
                str(index),  # 序号
                book.title,
                book.author,
                book.format.upper() if book.format else "",
                size_display,
                crawl_time_display,
                tags_display,
                categories_display,
                view_file_button,  # 查看文件按钮
                preview_button,  # 预览按钮
                key=book.path
            )
        
        # 更新分页信息
        self._update_pagination_info()
        
        # 恢复光标位置 - 优先根据焦点路径恢复位置
        if old_focus_path and len(table.rows) > 0:
            # 根据焦点路径找到新位置
            for i, row_key in enumerate(table.rows.keys()):
                if hasattr(row_key, 'value'):
                    book_path = str(row_key.value)
                else:
                    book_path = str(row_key)
                
                if book_path == old_focus_path:
                    # 找到焦点路径对应的行，设置光标位置
                    if hasattr(table, 'cursor_coordinate'):
                        from textual.coordinate import Coordinate
                        table.cursor_coordinate = Coordinate(row=i, column=0)
                    # 使用move_cursor方法设置光标位置
                    if hasattr(table, 'move_cursor'):
                        table.move_cursor(row=i)
                    break
        elif old_cursor_row is not None and len(table.rows) > 0:
            # 如果没有焦点路径，使用原来的光标行
            new_cursor_row = min(old_cursor_row, len(table.rows) - 1)
            
            # 确保光标坐标同步
            if hasattr(table, 'cursor_coordinate'):
                from textual.coordinate import Coordinate
                table.cursor_coordinate = Coordinate(row=new_cursor_row, column=0)
            # 使用move_cursor方法设置光标位置
            if hasattr(table, 'move_cursor'):
                table.move_cursor(row=new_cursor_row)
        
        # 强制刷新表格显示以确保选中状态正确显示
        table.refresh()
        
        # 更新状态信息，显示当前页选中数量
        self._update_status()
    
    def _refresh_table(self) -> None:
        """强制重新渲染表格，确保选中状态正确显示"""
        # 直接调用_load_books()来重新渲染整个表格
        self._load_books()
    
    def on_data_table_row_selected(self, event) -> None:
        """
        数据表行选择时的回调
        说明：不在行选择事件中切换选中状态，避免点击任意列都触发选中翻转。
        仅用于更新光标/高亮，具体切换逻辑在 on_data_table_cell_selected 中处理。
        """
        # 行选择事件不做选中切换，保持与单元格点击逻辑一致
        return
    
    @on(events.Key)
    def on_key(self, event: events.Key) -> None:
        """处理键盘事件"""
        # if event.key == "space":
        #     # 直接处理空格键，不依赖BINDINGS系统
        #     table = self.query_one("#batch-ops-table", DataTable)
            
        #     # 简化光标获取逻辑 - 直接使用表格的cursor_row
        #     current_row_index = getattr(table, 'cursor_row', None)
            
        #     # 如果cursor_row无效，尝试通过表格的焦点系统获取
        #     if current_row_index is None:
        #         try:
        #             # 尝试获取当前焦点行
        #             if hasattr(table, 'cursor_coordinate'):
        #                 coord = table.cursor_coordinate
        #                 if coord and hasattr(coord, 'row'):
        #                     current_row_index = coord.row
        #         except Exception:
        #             pass
            
        #     # 执行选择操作
        #     if current_row_index is not None and 0 <= current_row_index < len(table.rows):
        #         row_keys = list(table.rows.keys())
        #         row_key = row_keys[current_row_index]
        #         # 统一使用 row_key.value 获取书籍路径（与鼠标点击保持一致）
        #         if hasattr(row_key, 'value') and row_key.value:
        #             book_id = str(row_key.value)
        #         else:
        #             book_id = str(row_key)
        #         self._toggle_book_selection(book_id, table, current_row_index)
        #     else:
        #         # 如果无法确定当前行，显示提示信息
        #         self.notify("请先选择一行", severity="warning")
            
        #     event.stop()
        if event.key == "escape":
            # ESC 只关闭本弹窗，不停后台去重检测。
            # 需求：批量去重（对话框模式 / 静默模式）在离开页面后仍继续执行，
            # 只有关闭整个系统（App 退出）才停止；App.on_unmount 与检测器
            # is_cancelled() 的 shutdown 判断共同保证“退出才停”。
            # 切勿在此广播 SmartDuplicateDetectorV3.request_cancel() 或
            # request_stop_idle_auto_dedup()——那会让“按 ESC 离开页面”误停任务。
            if getattr(self, '_dedup_detection_active', False):
                logger.info("用户按ESC离开批量页，后台去重检测继续执行（不停任务）")

            # 立即关闭对话框（不等待后台线程）
            self.dismiss({"refresh": self._needs_refresh, "cancelled": True})
            event.stop()
        # elif event.key == "d":
        #     # D键执行批量去重
        #     # 使用call_later异步执行,避免在同步函数中直接await
        #     import asyncio
        #     asyncio.create_task(self._find_duplicate_books())
        #     event.stop()
        elif event.key == "n":
            # N键下一页
            if self._current_page < self._total_pages:
                self._current_page += 1
                self._load_books()
            event.stop()
        elif event.key == "p":
            # P键上一页
            if self._current_page > 1:
                self._current_page -= 1
                self._load_books()
            event.stop()
        elif event.key == "down":
            # 下键：如果到达当前页底部且有下一页，则翻到下一页
            table = self.query_one("#batch-ops-table", DataTable)
            if (table.cursor_row == len(table.rows) - 1 and 
                self._current_page < self._total_pages):
                self._go_to_next_page()
                # 将光标移动到新页面的第一行
                table.move_cursor(row=0, column=0)  # 直接移动到第一行第一列
                event.prevent_default()
                event.stop()
        elif event.key == "up":
            # 上键：如果到达当前页顶部且有上一页，则翻到上一页
            table = self.query_one("#batch-ops-table", DataTable)
            if table.cursor_row == 0 and self._current_page > 1:
                self._go_to_prev_page()
                last_row_index = len(table.rows) - 1
                table.move_cursor(row=last_row_index, column=0)  # 直接移动到最后一行第一列
                event.prevent_default()
                event.stop()
        # 数字键功能 - 根据是否有选中项执行不同操作
        elif event.key in ["1", "2", "3", "4", "5", "6", "7", "8", "9", "0"]:
            # 0键映射到第10位
            target_position = 9 if event.key == "0" else int(event.key) - 1
            
            # 检查是否有选中项
            if self.selected_books:
                # 有选中项时，将当前光标所在行排序到指定位置
                self._move_to_position(target_position)
            else:
                # 没有选中项时，将光标移动到当前页对应行
                self._move_cursor_to_position(target_position)
            event.stop()

    @staticmethod
    def _book_size_bytes(book: Any) -> int:
        """文件大小（字节）：优先用数据库里的 file_size，历史数据回退到 size。"""
        try:
            return int(getattr(book, "file_size", 0) or getattr(book, "size", 0) or 0)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _column_key_of(event, table: DataTable) -> str:
        """按列键识别点击列（与书库页面一致），避免新增列后索引错位。"""
        try:
            return str(event.cell_key.column_key.value or "")
        except Exception:
            try:
                key = table.ordered_columns[event.coordinate.column].key
                return str(key.value if hasattr(key, "value") else key)
            except Exception:
                return ""

    def on_data_table_cell_selected(self, event) -> None:
        """
        单元格选择事件：设置光标位置，支持点击筛选和选中状态切换
        """
        table = event.data_table
        
        # 设置光标位置：使用move_cursor方法而不是直接赋值
        if hasattr(table, 'move_cursor'):
            table.move_cursor(row=event.coordinate.row)
        
        # 获取行索引与行键
        row_index = event.coordinate.row
        
        # 获取当前行的键（书籍路径）
        try:
            row_key = list(table.rows.keys())[row_index]
        except Exception:
            return
        if not row_key or not getattr(row_key, "value", None):
            return
        book_id = row_key.value
        
        # 获取当前页的数据
        start_index = (self._current_page - 1) * self._books_per_page
        book = None
        if row_index is not None and row_index < len(self._all_books) - start_index:
            book = self._all_books[start_index + row_index]
            
            if not book:
                return
        
        # 如果没有获取到书籍数据，直接返回
        if not book:
            return
        
        # 按列键分发，避免新增列后固定索引错位（与书库页面保持一致）
        column_key = self._column_key_of(event, table)

        if column_key == "view_action":
            self._view_file(book.path)
            event.stop()
            return

        if column_key == "preview_action":
            self._preview_book(book.path)
            event.stop()
            return

        if column_key == "selected":
            self._toggle_book_selection(str(book_id), table, row_index)
            event.stop()
            return

        if column_key in ("author", "format", "tags"):
            self._handle_column_filter(column_key, book)
            event.stop()
    
    def _toggle_book_selection(self, book_id: str, table: DataTable[str], row_index: int) -> None:
        """切换书籍选中状态"""
        try:
            # 获取行键对象
            if row_index < len(table.rows):
                row_key = list(table.rows.keys())[row_index]

                # 直接按列键定位选中列，不再依赖它位于表格末尾
                column_key = "selected"

                is_selected = self.selected_books.toggle(book_id)
                try:
                    table.update_cell(row_key, column_key, "✓" if is_selected else "□")
                except Exception:
                    # 如果update_cell失败，重新渲染表格
                    self._load_books()

                self._update_status()
        except Exception as e:
            # 如果出错，重新加载表格
            try:
                self._load_books()
            except Exception:
                pass
    
    def _handle_column_filter(self, column_key: str, book) -> None:
        """处理列筛选功能
        
        Args:
            column_key: 列键（author / format / tags）
            book: 书籍对象
        """
        try:
            # 按列键处理不同的筛选逻辑
            if column_key == "author":
                filter_value = book.author
                filter_type = "author"
                filter_display = f"作者: {filter_value}"
            elif column_key == "format":
                filter_value = book.format.lower().lstrip('.')
                filter_type = "format"
                filter_display = f"格式: {filter_value.upper()}"
            elif column_key == "tags":
                filter_value = book.tags if book.tags else ""
                filter_type = "tags"
                filter_display = f"标签: {filter_value}"
            else:
                # 爬取时间等其他列不提供点击筛选
                return
            
            # 如果筛选值为空，则不执行筛选
            if not filter_value:
                self.notify(f"{filter_display} 为空，无法筛选", severity="warning")
                return
            
            # 执行筛选操作
            self._perform_column_filter(filter_type, filter_value, filter_display)
            
        except Exception as e:
            logger.error(f"处理列筛选时出错: {e}")
            self.notify(f"筛选操作失败: {e}", severity="error")
    
    def _perform_column_filter(self, filter_type: str, filter_value: str, filter_display: str) -> None:
        """执行列筛选操作
        
        Args:
            filter_type: 筛选类型（author/format/tags）
            filter_value: 筛选值
            filter_display: 筛选显示文本
        """
        try:
            # 重置到第一页
            self._current_page = 1
            
            # 根据筛选类型设置不同的搜索条件
            if filter_type == "author":
                # 作者筛选
                self._search_keyword = ""
                self._selected_format = "all"
                self._selected_author = filter_value
                
                # 更新作者筛选下拉框
                author_filter = self.query_one("#search-author-filter", Select)
                author_filter.value = filter_value
                
            elif filter_type == "format":
                # 格式筛选
                self._search_keyword = ""
                self._selected_format = filter_value
                self._selected_author = "all"
                
                # 更新格式筛选下拉框
                format_filter = self.query_one("#search-format-filter", Select)
                format_filter.value = filter_value
                
            elif filter_type == "tags":
                # 标签筛选 - 使用关键词搜索
                self._search_keyword = filter_value
                self._selected_format = "all"
                self._selected_author = "all"
                
                # 更新搜索输入框
                search_input = self.query_one("#search-input-field", Input)
                search_input.value = filter_value
                
                # 重置下拉框
                format_filter = self.query_one("#search-format-filter", Select)
                format_filter.value = "all"
                author_filter = self.query_one("#search-author-filter", Select)
                author_filter.value = "all"
            
            # 重新加载书籍数据
            self._load_books()
            
            # 显示筛选结果通知
            total_books = len(self._all_books)
            self.notify(
                f"已按 {filter_display} 筛选，共找到 {total_books} 本书", 
                severity="information"
            )
            
        except Exception as e:
            logger.error(f"执行列筛选操作时出错: {e}")
            self.notify(f"筛选操作失败: {e}", severity="error")
    
    def _update_status(self) -> None:
        """更新状态信息"""
        status_label = self.query_one("#batch-ops-status", Label)
        selected_count = len(self.selected_books)

        # 计算当前页面的选中数量
        current_page_books = []
        if len(self._all_books) > 0:
            start_index = (self._current_page - 1) * self._books_per_page
            end_index = min(start_index + self._books_per_page, len(self._all_books))
            current_page_books = self._all_books[start_index:end_index]

        current_page_selected_count = sum(1 for book in current_page_books if book.path in self.selected_books)

        # 显示总选中数量和当前页选中数量
        if selected_count > 0:
            status_label.update(
                get_global_i18n().t("batch_ops.selected_info", count=selected_count, current_count=current_page_selected_count)
            )
        else:
            status_label.update(
                get_global_i18n().t("batch_ops.selected_count", count=selected_count)
            )

        # 全选按钮文案只取决于当前页是否有选中项，与爬取管理页一致
        try:
            toggle_button = self.query_one("#toggle-select-all-btn", Button)
            toggle_button.label = get_global_i18n().t(
                "common.deselect" if self._current_page_has_selection() else "common.select_all"
            )
        except Exception:
            pass

    @on(DataTable.HeaderSelected, "#batch-ops-table")
    def on_data_table_header_selected(self, event: DataTable.HeaderSelected) -> None:
        """数据表格表头点击事件 - 处理排序"""
        try:
            column_key = event.column_key.value or ""

            logger.debug(f"表头点击事件: column={column_key}")

            # 只对特定列进行排序：序号、标题、作者、格式、大小、标签
            sortable_columns = ["index", "title", "author", "format", "size", "crawl_time", "tags"]

            if column_key in sortable_columns:
                # 切换排序方向
                if self._sort_column == column_key:
                    self._sort_reverse = not self._sort_reverse
                else:
                    self._sort_column = column_key
                    self._sort_reverse = True  # 新列默认倒序

                # 执行排序
                self._sort_books(column_key, self._sort_reverse)

                # 重新加载表格显示
                self._load_books()

                # 显示排序提示（列名与书库页面保持同一套文案）
                t = get_global_i18n().t
                sort_direction = t("common.desc") if self._sort_reverse else t("common.asc")
                column_names = {
                    "index": "ID",
                    "title": t("common.book_name"),
                    "author": t("common.author"),
                    "format": t("common.format"),
                    "size": t("common.size"),
                    "crawl_time": t("common.crawl_time"),
                    "tags": t("common.tag")
                }
                column_name = column_names.get(column_key, column_key)
                status_label = self.query_one("#batch-ops-status", Label)
                current_status = str(
                    getattr(status_label, "renderable", None)
                    or getattr(status_label, "content", "")
                    or ""
                )
                status_label.update(f"已按 {column_name} {sort_direction} 排列 | {current_status}")

        except Exception as e:
            logger.error(f"表头点击事件处理失败: {e}")

    def _sort_books(self, column_key: str, reverse: bool) -> None:
        """根据指定列对书籍进行排序

        Args:
            column_key: 排序的列键
            reverse: 是否倒序
        """
        try:
            def get_sort_key(book: Any) -> Any:
                """获取排序键值"""
                if column_key == "index":
                    # 序号排序，使用路径作为唯一标识
                    return book.path
                elif column_key == "title":
                    # 标题排序
                    return book.title or ""
                elif column_key == "author":
                    # 作者排序
                    return book.author or ""
                elif column_key == "format":
                    # 格式排序，转换为小写进行比较
                    return book.format.lower() if book.format else ""
                elif column_key == "size":
                    # 大小排序，使用原始字节数（与书库页面一致）
                    return self._book_size_bytes(book)
                elif column_key == "crawl_time":
                    # 爬取时间排序，按 ISO 时间字符串比较（字典序即时间序）
                    return book.add_date or ""
                elif column_key == "tags":
                    # 标签排序
                    return book.tags or ""
                return None

            # 使用 sort 函数进行排序
            self._all_books.sort(key=get_sort_key, reverse=reverse)

            # 更新排序列表
            self._sorted_books = [book.path for book in self._all_books]

        except Exception as e:
            logger.error(f"排序失败: {e}")
    
    def _filter_books(self, books: List[Any]) -> List[Any]:
        """根据搜索关键词、文件格式和作者过滤书籍"""
        filtered_books = books

        # 按文件格式过滤
        if self._selected_format != "all":
            filtered_books = [
                book for book in filtered_books
                if book.format and hasattr(book.format, 'lower') and book.format.lower() and book.format.lower().lstrip('.') == (self._selected_format.lower() if self._selected_format else "")
            ]

        # 按作者过滤（简繁 / 大小写统一）
        if self._selected_author != "all":
            selected_author = normalize_match_text(self._selected_author or "")
            filtered_books = [
                book for book in filtered_books
                if selected_author and normalize_match_text(book.author) == selected_author
            ]

        # 应用书库高级筛选条件（与书库页面共用同一套判定逻辑）
        filtered_books = filter_books(
            filtered_books,
            self._library_filter,
            reading_info_getter=getattr(self.bookshelf, "get_book_reading_info", None),
        )

        # T 键同类搜索：在当前筛选结果内按规范化核心书名键精确匹配。
        # 搜索框仅作为可视提示，不参与普通子串匹配，避免短名误命中大量无关书。
        if getattr(self, '_similar_search_core', ''):
            core = self._similar_search_core
            return [
                book for book in filtered_books
                if normalize_book_title(getattr(book, 'title', '') or '') == core
            ]

        # 按名称搜索（支持标题、拼音、作者、标签；简繁与大小写统一）
        if self._search_keyword:
            keywords = [normalize_match_text(k.strip())
                        for k in self._search_keyword.split(',') if k.strip()]

            if keywords:
                def _book_hits(book: Any) -> bool:
                    fields = (
                        normalize_match_text(getattr(book, 'title', '') or ''),
                        normalize_match_text(getattr(book, 'author', '') or ''),
                        normalize_match_text(getattr(book, 'pinyin', '') or ''),
                        normalize_match_text(getattr(book, 'tags', '') or ''),
                    )
                    return any(k and k in field for k in keywords for field in fields)

                filtered_books = [book for book in filtered_books if _book_hits(book)]

        return filtered_books
    
    def _update_pagination_info(self) -> None:
        """更新分页信息"""
        page_info_label = self.query_one("#batch-ops-page-info", Label)
        
        # 构建筛选状态信息
        filter_conditions = []
        if self._search_keyword:
            filter_conditions.append(f"关键词: {self._search_keyword}")
        if self._selected_format != "all":
            filter_conditions.append(f"格式: {self._selected_format.upper()}")
        if self._selected_author != "all":
            filter_conditions.append(f"作者: {self._selected_author}")
        if self._library_filter and not self._library_filter.is_empty():
            filter_conditions.append(f"筛选: {self._library_filter.describe()}")
        
        # 如果有搜索条件，显示过滤后的结果信息
        if filter_conditions:
            filter_info = f" [筛选: {' + '.join(filter_conditions)}]"
            
            # 使用国际化文本，添加筛选状态信息
            if hasattr(self.i18n, 't'):
                base_text = get_global_i18n().t("batch_ops.page_info_filtered", 
                                               page=self._current_page, 
                                               total_pages=self._total_pages,
                                               filtered_count=len(self._all_books),
                                               total_count=len(self.bookshelf.get_all_books()))
                page_info_label.update(f"{base_text}{filter_info}")
            else:
                # 如果国际化不可用，使用默认文本
                page_info_label.update(
                    f"第 {self._current_page} 页，共 {self._total_pages} 页 | "
                    f"筛选结果: {len(self._all_books)} 本书，总数: {len(self.bookshelf.get_all_books())}{filter_info}"
                )
        else:
            # 没有筛选条件
            if hasattr(self.i18n, 't'):
                page_info_label.update(
                    get_global_i18n().t("batch_ops.page_info", 
                                       page=self._current_page, 
                                       total_pages=self._total_pages,
                                       total_books=len(self._all_books))
                )
            else:
                # 如果国际化不可用，使用默认文本
                page_info_label.update(
                    f"第 {self._current_page} 页，共 {self._total_pages} 页 | "
                    f"共 {len(self._all_books)} 本书"
                )
    
    def _view_file(self, book_path: str) -> None:
        """查看书籍文件（统一走 book_view_utils 的文件定位逻辑）。"""
        from src.ui.utils.book_view_utils import reveal_book_file
        reveal_book_file(self, book_path)

        # 更新分页按钮状态
        try:
            page_label = self.query_one("#page-info", Label)
            page_label.update(f"{self._current_page}/{self._total_pages}")
            
            # 更新分页按钮状态
            first_btn = self.query_one("#first-page-btn", Button)
            prev_btn = self.query_one("#prev-page-btn", Button) 
            next_btn = self.query_one("#next-page-btn", Button)
            last_btn = self.query_one("#last-page-btn", Button)
            
            # 设置按钮的禁用状态
            first_btn.disabled = self._current_page <= 1
            prev_btn.disabled = self._current_page <= 1
            next_btn.disabled = self._current_page >= self._total_pages
            last_btn.disabled = self._current_page >= self._total_pages
        except Exception as e:
            logger.error(f"更新分页按钮状态失败: {e}")

    def _preview_book(self, book_path: str) -> None:
        """预览书籍内容（统一书籍视图，兼具详情 / 查看文件 / 预览全部）。"""
        from src.ui.utils.book_view_utils import build_view_data, open_book_view

        try:
            if not os.path.exists(book_path):
                self.notify(get_global_i18n().t('common.file_not_exist'), severity="warning")
                return
            if self.bookshelf.get_book(book_path) is None:
                self.notify(get_global_i18n().t("common.book_not_found"), severity="error")
                return

            data = build_view_data(book_path, bookshelf=self.bookshelf)
            if not data.content.strip():
                self.notify(get_global_i18n().t("crawler.preview_empty"), severity="information")
                return
            open_book_view(self.app, data, self.theme_manager, "preview")
        except Exception as e:
            logger.error(f"预览书籍失败: {e}")
            self.notify(f"{get_global_i18n().t('crawler.preview_failed')}: {str(e)}", severity="error")

    def action_preview_book(self) -> None:
        """v 键 - 预览当前光标所在行的书籍"""
        table = self.query_one("#batch-ops-table", DataTable)
        row_index = getattr(table, 'cursor_row', None)
        if row_index is None or row_index < 0 or row_index >= len(table.rows):
            self.notify(get_global_i18n().t('batch_ops.preview_no_row'), severity="warning")
            return
        try:
            row_key = list(table.rows.keys())[row_index]
        except Exception:
            return
        if not row_key or not getattr(row_key, "value", None):
            return
        self._preview_book(str(row_key.value))

    def action_view_current_file(self) -> None:
        """F 键 - 打开当前光标所在行的书籍文件（与爬取管理页 F 一致）"""
        table = self.query_one("#batch-ops-table", DataTable)
        row_index = getattr(table, 'cursor_row', None)
        if row_index is None or row_index < 0 or row_index >= len(table.rows):
            self.notify(get_global_i18n().t('batch_ops.preview_no_row'), severity="warning")
            return
        try:
            row_key = list(table.rows.keys())[row_index]
        except Exception as e:
            logger.debug(f"获取当前光标行键失败: {e}")
            return
        book_path = str(getattr(row_key, 'value', None) or row_key)
        if not book_path:
            return
        # _view_file 统一走 reveal_book_file，与爬取管理页 F 的最终行为一致
        self._view_file(book_path)

    def action_copy_title(self) -> None:
        """y 键 - 复制当前光标所在行的书籍名（与爬取管理页 y 一致）"""
        try:
            table = self.query_one("#batch-ops-table", DataTable)
            row_index = getattr(table, 'cursor_row', None)
            if row_index is None or row_index < 0 or row_index >= len(table.rows):
                self.notify(get_global_i18n().t('duplicate_books.copy_title_no_row'), severity="warning")
                return

            row_key = list(table.rows.keys())[row_index]
            book_path = str(getattr(row_key, 'value', None) or row_key)

            # 优先按行键（书籍路径）反查数据源：表格可排序，行序未必等于 _all_books 顺序
            book = next((b for b in self._all_books if getattr(b, 'path', None) == book_path), None)
            if book is None:
                index = (self._current_page - 1) * self._books_per_page + row_index
                if 0 <= index < len(self._all_books):
                    candidate = self._all_books[index]
                    # 表格可排序，行序未必与数据源一致；路径对不上时宁可走单元格兜底
                    if getattr(candidate, 'path', None) == book_path:
                        book = candidate

            title = (getattr(book, 'title', '') or '') if book is not None else ''
            if not title:
                # 兜底：直接读取表格「书名」列
                try:
                    title = str(table.get_cell(row_key, 'title') or '')
                except Exception:
                    title = ''
            if not title:
                self.notify(get_global_i18n().t('duplicate_books.copy_title_empty'), severity="warning")
                return

            # 与书架页一致：去掉文件缺失标记前缀
            # 注意 🈚 是单个 Unicode 码点，不能用硬编码的切片长度
            for prefix in ("[🈚] ", "[书籍文件不存在] "):
                if title.startswith(prefix):
                    title = title[len(prefix):]
                    break

            self._copy_title_to_clipboard(title)
        except Exception as e:
            logger.error(f"复制当前行书籍名失败: {e}")
            self.notify(f"复制标题失败: {e}", severity="error")

    def action_find_similar(self) -> None:
        """T 键 - 在批量操作列表内搜索当前光标书籍的其他章节（同类搜索）。

        取当前行书名，用与合并模式相同的规范化规则提取核心书名键，然后按
        【键完全相等】过滤当前筛选结果。搜索框仅作为可视提示，不参与普通
        子串匹配，避免短名误命中大量无关书。
        """
        table = self.query_one("#batch-ops-table", DataTable)
        row_index = getattr(table, 'cursor_row', None)
        if row_index is None or row_index < 0 or row_index >= len(table.rows):
            self.notify(get_global_i18n().t('common.find_similar_no_row'), severity="warning")
            return

        try:
            row_key = list(table.rows.keys())[row_index]
        except Exception:
            self.notify(get_global_i18n().t('common.find_similar_no_row'), severity="warning")
            return
        book_path = str(getattr(row_key, 'value', None) or row_key)

        # 表格可排序，优先按行键（书籍路径）反查数据源
        book = next((b for b in self._all_books if getattr(b, 'path', None) == book_path), None)
        if book is None:
            index = (self._current_page - 1) * self._books_per_page + row_index
            if 0 <= index < len(self._all_books):
                candidate = self._all_books[index]
                if getattr(candidate, 'path', None) == book_path:
                    book = candidate

        raw_title = (getattr(book, 'title', '') or '').strip() if book is not None else ''
        if not raw_title:
            try:
                raw_title = str(table.get_cell(row_key, 'title') or '').strip()
            except Exception:
                raw_title = ''
        # 与复制标题一致：去掉文件缺失标记前缀
        for prefix in ("[🈚] ", "[书籍文件不存在] "):
            if raw_title.startswith(prefix):
                raw_title = raw_title[len(prefix):]
                break
        if not raw_title:
            return

        core = normalize_book_title(raw_title)
        if not core:
            self.notify(get_global_i18n().t('common.find_similar_no_key'), severity="warning")
            return

        # 进入同类搜索模式：写入搜索框作为可视提示，重置分页并重新加载
        self._similar_search_core = core
        self._search_keyword = raw_title
        try:
            search_input = self.query_one("#search-input-field", Input)
            search_input.value = raw_title
        except Exception:
            pass
        self._current_page = 1
        self._load_books()
        count = len(self._all_books)
        self.notify(
            get_global_i18n().t('common.find_similar_result', title=core, count=count),
            severity="information",
        )

    def _copy_title_to_clipboard(self, title: str) -> None:
        """把书名写入系统剪贴板（pyperclip 优先，失败则回退到平台命令）"""
        try:
            try:
                import pyperclip
                pyperclip.copy(title)
            except Exception:
                # pyperclip 未安装，或当前环境没有可用的剪贴板后端
                import subprocess
                import platform
                system = platform.system()
                if system == 'Darwin':
                    subprocess.run(['pbcopy'], input=title, text=True, check=True)
                elif system == 'Windows':
                    subprocess.run(['clip'], input=title, text=True, check=True, shell=True)
                else:
                    try:
                        subprocess.run(['xclip', '-selection', 'clipboard'], input=title, text=True, check=True)
                    except (subprocess.SubprocessError, FileNotFoundError):
                        subprocess.run(['xsel', '--clipboard', '--input'], input=title, text=True, check=True)

            self.notify(
                get_global_i18n().t('duplicate_books.copy_title_success', title=title),
                severity="information",
            )
        except Exception as copy_error:
            logger.error(f"复制书名到剪贴板失败: {copy_error}")
            self.notify(get_global_i18n().t('duplicate_books.copy_title_failed'), severity="error")

    # 通过 BINDINGS 触发的动作（保留 on_key 作为过渡）
    def action_toggle_row(self) -> None:
        """切换当前行选中状态"""
        table = self.query_one("#batch-ops-table", DataTable)
        
        # 简化光标获取逻辑 - 直接使用表格的cursor_row
        current_row_index = getattr(table, 'cursor_row', None)
        
        # 如果cursor_row无效，尝试通过表格的焦点系统获取
        if current_row_index is None:
            try:
                # 尝试获取当前焦点行
                if hasattr(table, 'cursor_coordinate'):
                    coord = table.cursor_coordinate
                    if coord and hasattr(coord, 'row'):
                        current_row_index = coord.row
            except Exception:
                pass
        
        # 执行选择操作
        if current_row_index is not None and 0 <= current_row_index < len(table.rows):
            row_keys = list(table.rows.keys())
            row_key = row_keys[current_row_index]
            # 统一使用 row_key.value 获取书籍路径（与鼠标点击保持一致）
            if hasattr(row_key, 'value') and row_key.value:
                book_id = str(row_key.value)
            else:
                book_id = str(row_key)
            self._toggle_book_selection(book_id, table, current_row_index)
        else:
            # 如果无法确定当前行，显示提示信息
            self.notify("请先选择一行", severity="warning")

    def action_next_page(self) -> None:
        """下一页"""
        self._go_to_next_page()

    def action_prev_page(self) -> None:
        """上一页"""
        self._go_to_prev_page()
    
    def action_jump_to(self) -> None:
        self._show_jump_dialog()

    # 分页导航方法
    def _go_to_first_page(self) -> None:
        """跳转到第一页"""
        if self._current_page != 1:
            self._current_page = 1
            self._load_books()
    
    def _go_to_prev_page(self) -> None:
        """跳转到上一页"""
        if self._current_page > 1:
            self._current_page -= 1
            self._load_books()
    
    def _go_to_next_page(self) -> None:
        """跳转到下一页"""
        if self._current_page < self._total_pages:
            self._current_page += 1
            self._load_books()
    
    def _go_to_last_page(self) -> None:
        """跳转到最后一页"""
        if self._current_page != self._total_pages:
            self._current_page = self._total_pages
            self._load_books()
    
    def _show_jump_dialog(self) -> None:
        """显示跳转页码对话框"""
        def handle_jump_result(result: Optional[str]) -> None:
            """处理跳转结果"""
            if result and result.strip():
                try:
                    page_num = int(result.strip())
                    if 1 <= page_num <= self._total_pages:
                        if page_num != self._current_page:
                            self._current_page = page_num
                            self._load_books()
                    else:
                        self.notify(
                            get_global_i18n().t("batch_ops.page_error_info", pages=self._total_pages), 
                            severity="error"
                        )
                except ValueError:
                    self.notify(get_global_i18n().t("batch_ops.page_error"), severity="error")
        
        # 导入并显示页码输入对话框
        from src.ui.dialogs.input_dialog import InputDialog
        dialog = InputDialog(
            self.theme_manager,
            title=get_global_i18n().t("bookshelf.jump_to"),
            prompt=f"{get_global_i18n().t('batch_ops.type_num')} (1-{self._total_pages})",
            placeholder=f"{get_global_i18n().t('batch_ops.current')}: {self._current_page}/{self._total_pages}"
        )
        self.app.push_screen(dialog, handle_jump_result)

    def _mark_changed(self) -> None:
        """记录本次操作改动了书籍数据，但保持批量操作弹窗打开。

        各操作在调用本方法前已更新数据并清空选中集合；这里统一重绘弹窗内的
        列表、勾选列与状态栏（停留在弹窗时必须让界面与数据保持一致），并累计
        「最终关闭弹窗时刷新书库」的标志，避免每做一次操作就退回书库页面。
        """
        self._needs_refresh = True
        try:
            self._load_books()
            self._update_status()
        except Exception as e:
            logger.debug(f"刷新批量操作弹窗列表失败: {e}")

    def action_cancel(self) -> None:
        """取消返回（仅此处的用户主动关闭才会退出弹窗）"""
        self.dismiss({"refresh": self._needs_refresh})

    def action_clear_search_params(self) -> None:
        """清除搜索参数"""
        self.query_one("#search-input-field", Input).value = ""
        self.query_one("#search-input-field", Input).placeholder = get_global_i18n().t("bookshelf.search_placeholder")
        self.query_one("#search-author-filter", Select).value = "all"
        self.query_one("#search-format-filter", Select).value = "all"
        self._library_filter = None
        self.query_one("#search-input-field", Input).focus()
        self._perform_search()

    def action_open_library_filter(self) -> None:
        """f键 - 打开高级筛选"""
        self._show_library_filter()

    def _show_library_filter(self) -> None:
        """打开高级筛选；确定后把条件应用到批量操作列表。"""
        from src.ui.dialogs.library_filter_dialog import LibraryFilterDialog

        def on_close(result: Optional[Dict[str, Any]]) -> None:
            if result is None:
                return
            condition_data = result.get("filter")
            self._library_filter = (
                LibraryFilter.from_dict(condition_data) if condition_data else None
            )
            self._current_page = 1
            self._load_books()
            if self._library_filter and not self._library_filter.is_empty():
                self.notify(
                    get_global_i18n().t(
                        "library_filter.active", name=self._library_filter.describe()
                    ),
                    severity="information",
                )
                if not self._all_books:
                    self.notify(
                        get_global_i18n().t("library_filter.no_result"),
                        severity="warning",
                    )

        self.app.push_screen(
            LibraryFilterDialog(self.theme_manager, self._library_filter), on_close
        )

    def action_view_logs(self) -> None:
        """打开日志查看器弹窗"""
        self._open_log_viewer()

    def _current_page_book_paths(self) -> List[str]:
        """获取当前页书籍路径列表，直接由数据源切片得到（与爬取管理页一致）。"""
        start_index = (self._current_page - 1) * self._books_per_page
        end_index = min(start_index + self._books_per_page, len(self._all_books))
        return [book.path for book in self._all_books[start_index:end_index]]

    def _current_page_has_selection(self) -> bool:
        """当前页是否存在已选中的书籍。"""
        return any(path in self.selected_books for path in self._current_page_book_paths())

    def action_toggle_select_all(self) -> None:
        """a键 - 切换全选/取消全选（仅依据当前页的选中状态）"""
        if self._current_page_has_selection():
            self._deselect_all_books()
        else:
            self._select_all_books()

    def _resolve_selected_sources(self) -> Dict[int, List[Dict[str, Any]]]:
        """
        把选中的书库书籍反查为来源信息

        书库书籍本身不保存来源，需通过 crawl_history.file_path 反查其
        来源站点与原始书籍ID，返回 {site_id: [{novel_id, novel_title}]}。
        查不到来源的书籍（例如已合并过的书）会被忽略——它们没有可登记的原始ID。

        Returns:
            Dict[int, List[Dict[str, Any]]]: 按站点归拢的来源列表
        """
        db = getattr(self.bookshelf, 'db_manager', None)
        paths = list(self.selected_books.selected_paths())
        if not db or not paths:
            return {}

        try:
            source_map = db.get_crawl_history_source_map(paths)
        except Exception as e:
            logger.error(f"反查选中书籍来源失败: {e}")
            return {}

        grouped: Dict[int, List[Dict[str, Any]]] = {}
        for path in paths:
            info = source_map.get(os.path.abspath(path)) or {}
            site_id = info.get('site_id')
            novel_id = str(info.get('novel_id') or '').strip()
            if not site_id or (not novel_id and not path):
                continue
            grouped.setdefault(int(site_id), []).append({
                'novel_id': novel_id,
                'novel_title': os.path.splitext(os.path.basename(path))[0],
                'file_path': path,
            })
        return grouped

    def _mark_selected_as_crawled(self) -> None:
        """P4.23：补录已爬取账本，统一走通用预览 + ``_run_batch``。"""
        t = get_global_i18n().t
        paths = self.selected_books.selected_paths()
        if not paths:
            self.notify(t("common.no_book_selected"), severity="warning")
            return
        db = getattr(self.bookshelf, 'db_manager', None)
        if not db:
            return
        grouped = self._resolve_selected_sources()
        if not grouped:
            self.notify(t("batch_ops.mark_crawled_no_source"), severity="warning")
            return
        preview = batch_preview_items(t("crawler.mark_crawled"), paths,
                                      before="", after=f"{len(grouped)} sites")

        def worker(context: TaskContext, _targets: Tuple[str, ...]) -> int:
            context.checkpoint()
            total = 0
            for site_id, sources in grouped.items():
                try:
                    total += db.record_crawled_novel_ids(site_id, sources)
                except Exception as exc:
                    logger.error("补录已爬取记录失败 site=%s: %s", site_id, exc)
            return total

        def on_done(job: TaskJob, value: Any) -> None:
            if job.status == TaskStatus.SUCCEEDED:
                self.notify(t("batch_ops.mark_crawled_done", count=value or 0),
                            severity="information")

        self._run_batch("mark_crawled", paths, worker, preview,
                        title=t("crawler.mark_crawled"), on_done=on_done,
                        clear_selection=False, mark_changed=False)

    def _unmark_selected_as_crawled(self) -> None:
        """P4.23：剔除已爬取账本，统一走通用预览 + ``_run_batch``。"""
        t = get_global_i18n().t
        paths = self.selected_books.selected_paths()
        if not paths:
            self.notify(t("common.no_book_selected"), severity="warning")
            return
        db = getattr(self.bookshelf, 'db_manager', None)
        if not db:
            return
        grouped = self._resolve_selected_sources()
        if not grouped:
            self.notify(t("batch_ops.mark_crawled_no_source"), severity="warning")
            return
        preview = batch_preview_items(t("crawler.unmark_crawled"), paths,
                                      before="", after=f"{len(grouped)} sites")

        def worker(context: TaskContext, _targets: Tuple[str, ...]) -> int:
            context.checkpoint()
            total = 0
            for site_id, sources in grouped.items():
                try:
                    total += db.unregister_crawled_novel_ids(
                        site_id, [s['novel_id'] for s in sources]
                    )
                except Exception as exc:
                    logger.error("剔除已爬取记录失败 site=%s: %s", site_id, exc)
            return total

        def on_done(job: TaskJob, value: Any) -> None:
            if job.status == TaskStatus.SUCCEEDED:
                self.notify(t("batch_ops.unmark_crawled_done", count=value or 0),
                            severity="information")

        self._run_batch("unmark_crawled", paths, worker, preview,
                        title=t("crawler.unmark_crawled"), on_done=on_done,
                        clear_selection=False, mark_changed=False)

    def action_merge_selected(self) -> None:
        """C键 - 合并选中的书籍（P4.7：统一走 _run_batch）"""
        self._merge_selected_books()

    def action_merge_mode(self) -> None:
        """z键 - 合并模式（排查书库全部书籍，不限定网站）"""
        self._open_batch_merge_mode()

    def _open_batch_merge_mode(self) -> None:
        """打开书库合并模式：排查书库中的全部书籍（不限定网站），分组后合并"""
        try:
            all_books = self.bookshelf.get_all_books()
            if not all_books:
                self.notify(get_global_i18n().t("batch_merge.no_groups"), severity="warning")
                return

            # 将书库书籍适配为合并模式所需的记录结构（不限定网站）
            all_history: List[Dict[str, Any]] = []
            for book in all_books:
                if getattr(book, "file_not_found", False):
                    continue
                all_history.append({
                    "novel_title": book.title or book.file_name,
                    "id": book.path,
                    "novel_id": book.path,
                    "file_path": book.path,
                    "crawl_time": getattr(book, "add_date", "") or "",
                    "status": "success",
                    "author": book.author,
                    "size": book.size,
                    "tags": book.tags,
                    "format": book.format,
                })

            if not all_history:
                self.notify(get_global_i18n().t("batch_merge.no_groups"), severity="warning")
                return

            from src.ui.dialogs.crawler_merge_mode_dialog import CrawlerMergeModeDialog

            def handle_merge_result(result: Optional[Dict[str, Any]]) -> None:
                # 无论取消还是完成都刷新列表（弹窗中可能删除了数据）
                if not result or not result.get('success'):
                    self._load_books()
                    return
                merged_groups = result.get('merged_groups', [])
                pending_deletes = result.get('pending_deletes', [])
                if not merged_groups and not pending_deletes:
                    self._load_books()
                    return
                self._run_batch_merge(merged_groups, pending_deletes)

            self.app.push_screen(
                CrawlerMergeModeDialog(
                    self.theme_manager,
                    all_history,
                    db_manager=self.bookshelf.db_manager,
                    site_id=0,
                    site_name=get_global_i18n().t("common.merge_mode"),
                    full_scan=True,
                    novel_site={},
                    library_mode=True,
                ),
                handle_merge_result,
            )
        except Exception as e:
            logger.error(f"打开书库合并模式失败: {e}")

    def _run_batch_merge(
        self,
        merged_groups: List[Dict[str, Any]],
        pending_deletes: List[Dict[str, Any]],
    ) -> None:
        """在后台线程执行书库合并与延迟删除，避免 UI 卡顿。

        整批合并共用一个回收站批次：源书的记录/关联数据/文件都会被快照，
        新生成的合并文件也登记在该批次，误操作后可按 U 或到回收站整体撤销。
        """
        # 手动合并优先级高于静默去重：暂停，合并完成后从原进度继续。
        app = self.app
        try:
            from src.core.idle_auto_dedup_manager import pause_idle_auto_dedup
            if pause_idle_auto_dedup(app):
                self.notify("已暂停静默去重，批量合并完成后自动继续", timeout=4)
        except Exception:
            pass

        from src.core.recycle_bin import OP_BATCH_MERGE, get_recycle_bin

        batch_id = get_recycle_bin(self.bookshelf.db_manager).create_batch(
            OP_BATCH_MERGE, "批量合并"
        )

        def _worker() -> None:
            total_merged = 0
            total_failed = 0
            total_deleted = 0
            try:
                for group_data in merged_groups:
                    selected_books = group_data.get('selected_books', [])
                    new_title = group_data.get('new_title', '')
                    if len(selected_books) < 2:
                        continue
                    if new_title:
                        new_title = new_title.replace('/', '').replace('\\', '').strip()
                    file_paths = [b.get('file_path') for b in selected_books if b.get('file_path')]
                    if len(file_paths) < 2:
                        continue
                    first = selected_books[0]
                    author = first.get('author', '') or ""
                    tags = first.get('tags', '') or ""
                    try:
                        new_book = self.bookshelf.merge_books(
                            file_paths, new_title, author, tags,
                            batch_id=batch_id, operation=OP_BATCH_MERGE,
                        )
                        if new_book:
                            total_merged += 1
                            app.call_from_thread(
                                self.notify,
                                get_global_i18n().t('batch_ops.merge_success', title=new_title),
                                timeout=2,
                            )
                        else:
                            total_failed += 1
                            app.call_from_thread(
                                self.notify,
                                get_global_i18n().t('batch_ops.merge_failed'),
                                severity="error",
                                timeout=3,
                            )
                    except Exception as ex:
                        total_failed += 1
                        logger.error(f"书库合并失败 [{new_title}]: {ex}")
                        app.call_from_thread(
                            self.notify,
                            get_global_i18n().t('batch_ops.merge_failed'),
                            severity="error",
                            timeout=3,
                        )

                # 执行延迟删除（合并详情中标记为待删除、且未被合并的书籍）
                for book in pending_deletes:
                    try:
                        fp = book.get('file_path')
                        if fp and self.bookshelf.remove_book(
                            fp, delete_file=True, operation=OP_BATCH_MERGE,
                            reason="批量合并待删除", batch_id=batch_id,
                        ):
                            total_deleted += 1
                    except Exception as ex:
                        logger.error(f"书库合并删除失败 {book.get('novel_title', '')}: {ex}")

                self._last_recycle_batch_id = batch_id if (total_merged or total_deleted) else None
                parts = []
                if total_merged or total_failed:
                    parts.append(get_global_i18n().t('merge_mode.result', merged=total_merged, failed=total_failed))
                if total_deleted > 0:
                    parts.append(get_global_i18n().t('merge_mode.deleted_info', count=total_deleted))
                if parts:
                    app.call_from_thread(self.notify, "".join(parts), timeout=4)
                if total_merged or total_deleted:
                    app.call_from_thread(
                        self.notify,
                        get_global_i18n().t("recycle_bin.undo_hint"),
                        timeout=6,
                    )
            finally:
                # 合并结束（无论成功失败）都恢复静默去重，从原进度继续
                try:
                    from src.core.idle_auto_dedup_manager import resume_idle_auto_dedup
                    resume_idle_auto_dedup(app)
                except Exception:
                    pass
                # 合并完成后保持弹窗打开，统一切回主线程重绘列表并累计刷新标志
                app.call_from_thread(self._mark_changed)

        self.app.run_worker(_worker, name="batch-merge-worker", thread=True)

    def action_compare_read(self) -> None:
        """D键 - 对比阅读选中的书籍"""
        import asyncio
        asyncio.create_task(self._compare_read_selected_books())

    def action_deduplicate(self) -> None:
        """u键 - 批量去重（打开前置选择弹窗）"""
        self._start_dedup_flow()

    def action_resume_dedup(self) -> None:
        """ctrl+d - 打开批量去重前置弹窗，可选择从暂存继续"""
        self._start_dedup_flow()

    def action_set_author(self) -> None:
        """w键 - 设置作者"""
        import asyncio
        asyncio.create_task(self._set_author_for_selected_books())

    def action_set_tags(self) -> None:
        """t键 - 设置标签"""
        import asyncio
        asyncio.create_task(self._set_tags_for_selected_books())

    def action_clear_tags(self) -> None:
        """Ctrl+T键 - 清空标签（P4.4：统一走 _run_batch）"""
        self._clear_tags_for_selected_books()

    def action_convert_traditional(self) -> None:
        """c键 - 繁体转换简体"""
        self._convert_traditional_to_simplified()

    def action_typeset_books(self) -> None:
        """s键 - 按当前排版规则重排选中的书籍（P4.3：统一走 _run_batch）"""
        self._typeset_selected_books()

    def action_delete_selected(self) -> None:
        """r键 - 删除选中的书籍"""
        self._delete_selected_books()

    def action_remove_missing(self) -> None:
        """R键 - 清理无效/不存在的书籍（P4.5：统一走 _run_batch）"""
        self._remove_missing_books()

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        """
        按钮按下时的回调
        
        Args:
            event: 按钮按下事件
        """
        if event.button.id == "toggle-select-all-btn":
            self.action_toggle_select_all()
        elif event.button.id == "invert-selection-btn":
            self._invert_selection()
        elif event.button.id == "move-up-btn":
            self._move_selected_book_up()
        elif event.button.id == "move-down-btn":
            self._move_selected_book_down()
        elif event.button.id == "merge-btn":
            self._merge_selected_books()
        elif event.button.id == "merge-mode-btn":
            self._open_batch_merge_mode()
        elif event.button.id == "compare-read-btn":
            await self._compare_read_selected_books()
        elif event.button.id == "find-duplicates-btn":
            self._start_dedup_flow()
        elif event.button.id == "mark-crawled-btn":
            self._mark_selected_as_crawled()
        elif event.button.id == "unmark-crawled-btn":
            self._unmark_selected_as_crawled()
        elif event.button.id == "delete-btn":
            self._delete_selected_books()
        elif event.button.id == "set-author-btn":
            await self._set_author_for_selected_books()
        elif event.button.id == "set-tags-btn":
            await self._set_tags_for_selected_books()
        elif event.button.id == "set-categories-btn":
            await self._set_categories_for_selected_books()
        elif event.button.id == "clear-tags-btn":
            self._clear_tags_for_selected_books()
        elif event.button.id == "convert-traditional-btn":
            self._convert_traditional_to_simplified()
        elif event.button.id == "typeset-btn":
            self._typeset_selected_books()
        elif event.button.id == "remove-missing-btn":
            self._remove_missing_books()
        elif event.button.id == "export-btn":
            self._export_selected_books()
        elif event.button.id == "import-btn":
            self._import_metadata_for_selected_books()
        elif event.button.id == "regex-rename-btn":
            self._regex_rename_selected_books()
        elif event.button.id == "search-btn":
            self._perform_search()
        elif event.button.id == "filter-btn":
            self._show_library_filter()
        elif event.button.id == "first-page-btn":
            self._go_to_first_page()
        elif event.button.id == "prev-page-btn":
            self._go_to_prev_page()
        elif event.button.id == "next-page-btn":
            self._go_to_next_page()
        elif event.button.id == "last-page-btn":
            self._go_to_last_page()
        elif event.button.id == "jump-page-btn":
            self._show_jump_dialog()
        elif event.button.id == "view-logs-btn":
            self._open_log_viewer()
        elif event.button.id == "recycle-bin-btn":
            self.action_open_recycle_bin()
        elif event.button.id == "cancel-btn":
            self.dismiss({"refresh": self._needs_refresh})
    
    def _set_current_page_selection(self, selected: bool) -> None:
        """按当前页数据切片统一设置选中状态，并刷新表格与状态。"""
        current_paths = self._current_page_book_paths()
        if selected:
            self.selected_books.select_page(current_paths)
        else:
            self.selected_books.clear_page(current_paths)
        self._load_books()

    def _select_all_books(self) -> None:
        """全选当前页"""
        self._set_current_page_selection(True)
    
    def _invert_selection(self) -> None:
        """反选当前页"""
        current_paths = self._current_page_book_paths()
        to_select = [path for path in current_paths if path not in self.selected_books]
        to_deselect = [path for path in current_paths if path in self.selected_books]
        self.selected_books.clear_page(to_deselect)
        self.selected_books.select_page(to_select)
        self._load_books()
    
    def _deselect_all_books(self) -> None:
        """取消选择当前页"""
        self._set_current_page_selection(False)
    
    # ─── 统一批量执行封装（N4 / P4.1） ───────────────────────────────
    # 各重操作只准备预览条目与领域 worker；调度、进度与终态收尾由此处承担，
    # 任务状态的唯一真源是注入的 TaskService（A1/A4/A5）。

    def _on_batch_progress(self, job: TaskJob, state: Dict[str, Any],
                           panel: TaskProgressPanel) -> None:
        """把后台任务的中间进度派回 UI 线程渲染；终态由 run_task 统一处理。"""
        if state.get("job_id") != job.id or job.status in TERMINAL:
            return
        call_on_ui_thread(self, panel.update_from_task, job)

    def _check_batch_permission(self, kind: str,
                                permission_key: Optional[str] = None) -> bool:
        """P4.22：写操作前的单一权限检查入口（沿用 ``app.has_permission``）。

        super_admin 模式下既有实现恒返回 True，不新增鉴权机制；无论放行与否
        都写入日志，便于审计每次批量写操作实际使用的权限键。
        """
        key = permission_key or batch_permission_key(kind)
        checker = getattr(self.app, "has_permission", None)
        try:
            allowed = True if checker is None else bool(checker(key))
        except Exception as exc:
            logger.warning("权限检查异常: operation=%s key=%s error=%s", kind, key, exc)
            allowed = False
        logger.info("权限检查: operation=%s permission_key=%s allowed=%s",
                    kind, key, allowed)
        if not allowed:
            self.notify(get_global_i18n().t("batch_ops.permission_denied", permission=key),
                        severity="error")
        return allowed

    def _run_batch(
        self,
        kind: str,
        paths: Sequence[str],
        worker: Callable[[TaskContext, Tuple[str, ...]], Any],
        preview: Sequence[PreviewItem],
        *,
        title: str,
        on_done: Optional[Callable[[TaskJob, Any], None]] = None,
        on_start: Optional[Callable[[], None]] = None,
        on_finally: Optional[Callable[[], None]] = None,
        clear_selection: bool = True,
        allow_empty_paths: bool = False,
        mark_changed: bool = True,
        concurrency_key: Optional[str] = None,
        permission_key: Optional[str] = None,
    ) -> None:
        """统一批量执行入口：权限校验 → 通用预览 → 后台任务 → 终态收尾。

        ``worker(context, targets)`` 在 ``TaskService`` 的后台线程运行，返回值
        经 ``on_done(job, value)`` 交回 UI 线程；``on_start`` / ``on_finally``
        在 UI 线程成对执行，供静默去重这类必须成对收尾的逻辑复用。
        P4.22 起每个写操作先按 ``kind`` 查 ``BATCH_PERMISSION_KEYS`` 校验权限。
        """
        t = get_global_i18n().t
        if not self._check_batch_permission(kind, permission_key):
            return
        # 与 run_task 共用同一个 TaskService：进度面板、取消按钮、任务查询
        # 读到的都是同一份状态，避免各自建服务造成状态分裂。
        service = self.get_task_service()
        targets = tuple(paths)
        if not targets and not allow_empty_paths:
            self.notify(t("common.no_book_selected"), severity="warning")
            return

        def on_confirm(confirmed: Optional[bool]) -> None:
            if not confirmed:
                return
            panel = self.query_one("#batch-task-progress", TaskProgressPanel)
            panel.task_service = service
            state: Dict[str, Any] = {"job_id": None, "result": None}
            unsubscribe = service.subscribe(
                lambda job: self._on_batch_progress(job, state, panel)
            )

            def task_worker(context: TaskContext) -> None:
                state["result"] = worker(context, targets)

            def finish(job: TaskJob) -> None:
                try:
                    unsubscribe()
                    panel.update_from_task(job)
                    if on_done is not None:
                        on_done(job, state["result"])
                    if job.status == TaskStatus.SUCCEEDED:
                        if clear_selection:
                            self.selected_books.clear()
                            self._clear_table_selection()
                        self._load_books()
                        self._update_status()
                    elif job.status == TaskStatus.CANCELLED:
                        self.notify(t("batch_ops.batch_cancelled"), severity="warning")
                    else:
                        info = job.error_info
                        error = info.message if info else describe(ErrorCode.UNKNOWN.value)
                        self.notify(t("batch_ops.batch_failed", error=error), severity="error")
                finally:
                    if on_finally is not None:
                        on_finally()

            if on_start is not None:
                on_start()
            try:
                # P2.27：run_task 内部调用 TaskService.submit() 启动唯一后台线程
                job = self.run_task(
                    kind, task_worker, on_success=finish, on_failure=finish,
                    mark_changed=mark_changed, concurrency_key=concurrency_key,
                )
                state["job_id"] = job.id
                panel.bind_task(job.id)
            except Exception as exc:
                unsubscribe()
                logger.error(f"提交批量任务失败 [{kind}]: {exc}")
                self.notify(t("batch_ops.batch_failed", error=str(exc)), severity="error")
                if on_finally is not None:
                    on_finally()

        self.app.push_screen(
            OperationPreviewDialog(title, preview, confirm_text=t("common.confirm")),
            callback=on_confirm,
        )

    def _delete_selected_books(self) -> None:
        """删除选中的书籍（整批进回收站，可按批次撤销；P4.6：后台化）。"""
        t = get_global_i18n().t
        paths = self.selected_books.selected_paths()
        if not paths:
            self.notify(t("common.no_book_selected"), severity="warning")
            return
        preview = batch_preview_items(t("common.delete_selected"), paths,
                                      before="在书库中", after="移入回收站", risk="high")

        def worker(context: TaskContext, targets: Tuple[str, ...]) -> Dict[str, Any]:
            from src.core.recycle_bin import OP_DELETE, get_recycle_bin

            context.checkpoint()
            batch_id = get_recycle_bin(self.bookshelf.db_manager).create_batch(
                OP_DELETE, "批量删除"
            )
            deleted = 0
            for index, book_id in enumerate(targets, start=1):
                context.checkpoint()
                if self.bookshelf.remove_book(
                    book_id, delete_file=True, operation=OP_DELETE,
                    reason="批量删除", batch_id=batch_id,
                ):
                    deleted += 1
                context.update_progress(index, len(targets), t("batch_ops.batch_running"))
            return {"deleted": deleted, "batch_id": batch_id}

        def on_done(job: TaskJob, value: Any) -> None:
            if job.status != TaskStatus.SUCCEEDED or not isinstance(value, dict):
                return
            deleted = value["deleted"]
            self._last_recycle_batch_id = value["batch_id"] if deleted else None
            self.notify(t("batch_ops.books_deleted", count=deleted),
                        severity="information")
            if deleted:
                self.notify(t("recycle_bin.undo_hint"),
                            severity="information", timeout=6)

        self._run_batch("delete_selected", paths, worker, preview,
                        title=t("batch_ops.delete_confirm"), on_done=on_done)

    def _get_operation_log(self):
        """P4.14：U 键撤销的统一日志入口；可注入绑定自定义 DB 的实例。"""
        injected = getattr(self, "operation_log", None)
        if injected is not None:
            return injected
        from src.core.operation_log import OperationLog

        return OperationLog.get_instance()

    def action_undo_last_operation(self) -> None:
        """U 键 - 撤销最近一次可撤销批次（P4.14：统一走 OperationLog）。"""
        t = get_global_i18n().t
        log = self._get_operation_log()
        # 预检保持老行为：没有可撤销批次时不弹确认框，只提示
        if log.latest_undoable() is None:
            self._last_recycle_batch_id = None
            self.notify(t("recycle_bin.no_undo"), severity="warning")
            return

        from src.ui.dialogs.confirm_dialog import ConfirmDialog

        def on_confirm(confirmed: Optional[bool]) -> None:
            if not confirmed:
                return
            # 单一真源：批次选择、状态同步与回收站恢复全部由 OperationLog 承担
            report = log.undo_latest()
            if report.get("status") != "undone":
                self.notify(t("recycle_bin.no_undo"), severity="warning")
                return
            self._last_recycle_batch_id = None
            try:
                from src.ui.messages import RefreshBookshelfMessage
                self.bookshelf._load_books()
                self.app.post_message(RefreshBookshelfMessage())
            except Exception:
                pass
            self.notify(t("recycle_bin.undo_success", count=(report.get("db") or {}).get("ok", 0)),
                        severity="information")
            self._load_books()
            self._mark_changed()

        self.app.push_screen(
            ConfirmDialog(
                self.theme_manager,
                t("recycle_bin.undo_confirm"),
                t("recycle_bin.undo_confirm_message"),
            ),
            on_confirm,
        )

    def action_open_recycle_bin(self) -> None:
        """B 键 - 打开回收站。"""
        from src.ui.dialogs.recycle_bin_dialog import RecycleBinDialog

        def on_close(result: Optional[Dict[str, Any]]) -> None:
            if result and result.get("refresh"):
                self.bookshelf._load_books()
                self._load_books()
                self._mark_changed()

        self.app.push_screen(
            RecycleBinDialog(self.theme_manager, self.bookshelf), on_close
        )
    
    async def _compare_read_selected_books(self) -> None:
        """对比阅读选中的书籍"""
        # 验证选中数量
        if len(self.selected_books) < 2:
            self.notify(get_global_i18n().t("batch_ops.compare_read_min_2"), severity="warning")
            return
        
        if len(self.selected_books) > 4:
            self.notify(get_global_i18n().t("batch_ops.compare_read_max_4"), severity="warning")
            return
        
        try:
            # 导入对比阅读屏幕
            from src.ui.screens.compare_reader_screen import CompareReaderScreen
            
            # 获取选中的书籍路径列表（保持选择顺序）
            book_paths = list(self.selected_books)[:4]  # 最多4个
            
            # 打开对比阅读屏幕
            self.app.push_screen(
                CompareReaderScreen(
                    book_paths=book_paths,
                    theme_manager=self.theme_manager,
                    bookshelf=self.bookshelf
                )
            )
            
            logger.info(f"开始对比阅读，共 {len(book_paths)} 本书")
            
        except Exception as e:
            logger.error(f"打开对比阅读失败: {e}")
            self.notify(f"打开对比阅读失败: {e}", severity="error")
    
    def _export_selected_books(self) -> None:
        """P4.21：字段可选的 CSV 导出，写文件走通用预览 + 后台任务。"""
        t = get_global_i18n().t
        paths = self.selected_books.selected_paths()
        if not paths:
            self.notify(t("common.no_book_selected"), severity="warning")
            return
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        default_path = os.path.join(os.path.expanduser("~"), "Downloads",
                                    f"books_export_{timestamp}.csv")

        def on_form(result: Optional[Dict[str, Any]]) -> None:
            if not result:
                return
            fields = tuple(result.get("fields") or ())
            if not fields:
                self.notify(t("batch_ops.metadata_no_fields"), severity="warning")
                return
            raw_path = str(result.get("path") or "").strip()
            if not raw_path:
                self.notify(t("batch_ops.metadata_no_path"), severity="warning")
                return
            out_path = os.path.abspath(os.path.expanduser(raw_path))
            preview = batch_preview_items(
                t("batch_ops.metadata_export_action"), paths,
                before=t("batch_ops.metadata_import_before"),
                after=", ".join(fields),
            )

            def worker(context: TaskContext, targets: Tuple[str, ...]) -> int:
                context.checkpoint()
                rows = []
                for path in targets:
                    book = self.bookshelf.get_book(path)
                    if book is not None:
                        rows.append(book_metadata_row(book, fields))
                os.makedirs(os.path.dirname(out_path), exist_ok=True)
                with open(out_path, "w", encoding="utf-8-sig", newline="") as handle:
                    handle.write(metadata_rows_to_csv(rows, fields))
                context.update_progress(len(targets), len(targets),
                                        t("batch_ops.batch_running"))
                return len(rows)

            def on_done(job: TaskJob, value: Any) -> None:
                if job.status == TaskStatus.SUCCEEDED:
                    self.notify(t("batch_ops.metadata_export_done",
                                  count=value or 0, path=out_path),
                                severity="information")

            self._run_batch("export_metadata", paths, worker, preview,
                            title=t("batch_ops.metadata_export_confirm"),
                            on_done=on_done, clear_selection=False,
                            mark_changed=False)

        self.app.push_screen(
            BatchFormDialog(
                t("batch_ops.metadata_export_title"),
                [
                    BatchFormField(
                        "fields", t("batch_ops.metadata_fields_label"),
                        kind=BATCH_FORM_CHECKBOXES,
                        default=tuple(METADATA_EXPORT_FIELDS),
                        options=metadata_field_options(t),
                    ),
                    BatchFormField("path", t("batch_ops.metadata_path_label"),
                                   default=default_path),
                ],
                description=t("batch_ops.metadata_export_desc"),
            ),
            callback=on_form,
        )

    def _import_metadata_for_selected_books(self) -> None:
        """P4.21：CSV 按 ``path`` 匹配导入；解析在预览阶段完成，写入走后台。"""
        t = get_global_i18n().t

        def on_form(result: Optional[Dict[str, Any]]) -> None:
            if not result:
                return
            raw_path = str(result.get("path") or "").strip()
            if not raw_path:
                self.notify(t("batch_ops.metadata_no_file"), severity="warning")
                return
            csv_path = os.path.abspath(os.path.expanduser(raw_path))
            try:
                with open(csv_path, "r", encoding="utf-8-sig", newline="") as handle:
                    rows = parse_metadata_csv(handle.read(), METADATA_EDITABLE_FIELDS)
            except (OSError, UnicodeError, ValueError, csv.Error) as exc:
                logger.warning("元数据 CSV 解析失败 [%s]: %s", csv_path, exc)
                self.notify(t("batch_ops.metadata_import_invalid", error=str(exc)),
                            severity="error")
                return
            if not rows:
                self.notify(t("batch_ops.metadata_no_match"), severity="warning")
                return

            matched_paths: List[str] = []
            for row in rows:
                resolved = self.bookshelf._resolve_book_path(row[METADATA_MATCH_FIELD])
                if resolved and resolved not in matched_paths:
                    matched_paths.append(resolved)
            if not matched_paths:
                self.notify(t("batch_ops.metadata_no_match"), severity="warning")
                return
            fields = tuple(f for f in METADATA_EDITABLE_FIELDS
                           if any(f in row for row in rows))
            preview = batch_preview_items(
                t("batch_ops.metadata_import_action"), matched_paths,
                before=t("batch_ops.metadata_import_before"),
                after=", ".join(fields),
            )

            def worker(context: TaskContext, _targets: Tuple[str, ...]) -> int:
                context.checkpoint()
                count = self.bookshelf.apply_metadata_rows(rows, fields)
                context.update_progress(len(matched_paths), len(matched_paths),
                                        t("batch_ops.batch_running"))
                return count

            def on_done(job: TaskJob, value: Any) -> None:
                if job.status == TaskStatus.SUCCEEDED:
                    self.notify(t("batch_ops.metadata_import_done", count=value or 0),
                                severity="information")

            self._run_batch("import_metadata", matched_paths, worker, preview,
                            title=t("batch_ops.metadata_import_confirm"),
                            on_done=on_done)

        self.app.push_screen(
            BatchFormDialog(
                t("batch_ops.metadata_import_title"),
                [BatchFormField("path", t("batch_ops.metadata_import_path_label"),
                                kind=BATCH_FORM_FILEPICKER,
                                placeholder=t("batch_ops.metadata_import_placeholder"),
                                file_extensions=(".csv",))],
                description=t("batch_ops.metadata_import_desc"),
                example=metadata_example_csv(),
            ),
            callback=on_form,
        )

    def _regex_rename_selected_books(self) -> None:
        """P4.21：正则改名先预览后执行；非法正则在预览阶段拦截，不建任务。"""
        t = get_global_i18n().t
        paths = self.selected_books.selected_paths()
        if not paths:
            self.notify(t("common.no_book_selected"), severity="warning")
            return

        def on_form(result: Optional[Dict[str, Any]]) -> None:
            if not result:
                return
            pattern = str(result.get("pattern") or "")
            replacement = str(result.get("replacement") or "")
            if not pattern:
                self.notify(t("batch_ops.regex_invalid",
                              error=t("batch_ops.regex_empty")), severity="error")
                return
            source_rows = []
            for path in paths:
                book = self.bookshelf.get_book(path)
                if book is not None:
                    source_rows.append(book_metadata_row(book, ("title",)))
            if not source_rows:
                self.notify(t("batch_ops.no_valid_books"), severity="warning")
                return
            try:
                rename_rows = regex_rename_rows(source_rows, pattern, replacement, "title")
            except (re.error, ValueError) as exc:
                logger.warning("正则改名预览失败: %s", exc)
                self.notify(t("batch_ops.regex_invalid", error=str(exc)),
                            severity="error")
                return
            source_paths = [row[METADATA_MATCH_FIELD] for row in source_rows]
            preview = batch_preview_items(
                t("batch_ops.regex_rename_action"), source_paths,
                before_values=[row["title"] for row in source_rows],
                after_values=[row["title"] for row in rename_rows],
                risk="medium",
            )

            def worker(context: TaskContext, _targets: Tuple[str, ...]) -> int:
                context.checkpoint()
                count = self.bookshelf.apply_metadata_rows(rename_rows, ("title",))
                context.update_progress(len(source_paths), len(source_paths),
                                        t("batch_ops.batch_running"))
                return count

            def on_done(job: TaskJob, value: Any) -> None:
                if job.status == TaskStatus.SUCCEEDED:
                    self.notify(t("batch_ops.regex_rename_done", count=value or 0),
                                severity="information")

            self._run_batch("regex_rename", source_paths, worker, preview,
                            title=t("batch_ops.regex_rename_confirm"),
                            on_done=on_done)

        self.app.push_screen(
            BatchFormDialog(
                t("batch_ops.regex_rename_title"),
                [
                    BatchFormField("pattern", t("batch_ops.regex_pattern_label"),
                                   placeholder=t("batch_ops.regex_pattern_placeholder")),
                    BatchFormField("replacement", t("batch_ops.regex_replacement_label"),
                                   placeholder=t("batch_ops.regex_replacement_placeholder")),
                ],
                description=t("batch_ops.regex_rename_desc"),
                centered=True,
            ),
            callback=on_form,
        )

    async def _set_author_for_selected_books(self) -> None:
        """P4.23：批量设置作者，统一走通用预览 + ``_run_batch``。"""
        t = get_global_i18n().t
        paths = self.selected_books.selected_paths()
        if not paths:
            self.notify(t("common.no_book_selected"), severity="warning")
            return

        def handle_author_input(author: Optional[str]) -> None:
            if not author:
                return
            preview = batch_preview_items(t("common.set_author"), paths,
                                          before="", after=author)

            def worker(context: TaskContext, targets: Tuple[str, ...]) -> int:
                context.checkpoint()
                return self.bookshelf.batch_set_author(list(targets), author)

            def on_done(job: TaskJob, value: Any) -> None:
                if job.status == TaskStatus.SUCCEEDED:
                    self.notify(t("batch_ops.books_author_updated", count=value or 0),
                                severity="information")

            self._run_batch("set_author", paths, worker, preview,
                            title=t("common.set_author"), on_done=on_done)

        self.app.push_screen(
            BatchInputDialog(t("common.set_author"), t("common.author"),
                             t("common.set_author")),
            callback=handle_author_input,
        )

    async def _set_tags_for_selected_books(self) -> None:
        """P4.20：标签编辑（覆盖/追加/移除），统一走通用预览与 ``_run_batch``。"""
        t = get_global_i18n().t
        paths = self.selected_books.selected_paths()
        if not paths:
            self.notify(t("common.no_book_selected"), severity="warning")
            return

        mode_options = [
            (t("batch_ops.tag_mode_overwrite"), TAG_EDIT_OVERWRITE),
            (t("batch_ops.tag_mode_append"), TAG_EDIT_APPEND),
            (t("batch_ops.tag_mode_remove"), TAG_EDIT_REMOVE),
        ]
        mode_labels = dict(mode_options)

        def on_tags_edit(request: Any) -> None:
            if not isinstance(request, TagEditRequest):
                return
            if not request.tags:
                self.notify(t("batch_ops.tag_edit_empty"), severity="warning")
                return
            method_name = TAG_EDIT_METHODS.get(request.mode)
            notice_key = TAG_EDIT_NOTICE_KEYS.get(request.mode)
            if method_name is None or notice_key is None:
                return

            tags_text = ",".join(request.tags)
            mode_label = mode_labels.get(request.mode, request.mode)
            preview = batch_preview_items(
                t("common.set_tags"), paths,
                before=t("common.tag"),
                after=f"{mode_label} · {tags_text}",
            )

            def worker(context: TaskContext, targets: Tuple[str, ...]) -> int:
                context.checkpoint()
                context.update_progress(0, len(targets), t("batch_ops.batch_running"))
                count = getattr(self.bookshelf, method_name)(list(targets), list(request.tags))
                context.update_progress(len(targets), len(targets), t("batch_ops.batch_running"))
                return count

            def on_done(job: TaskJob, value: Any) -> None:
                if job.status == TaskStatus.SUCCEEDED:
                    self.notify(t(notice_key, count=value or 0), severity="information")

            self._run_batch("set_tags", paths, worker, preview,
                            title=t("batch_ops.tag_edit_confirm"), on_done=on_done)

        self.app.push_screen(
            BatchInputDialog(
                t("batch_ops.tag_edit_title"),
                t("common.tag"),
                t("batch_ops.tag_edit_description") + "\n" + t("common.comma_separated"),
                mode_options=mode_options,
                default_mode=TAG_EDIT_OVERWRITE,
            ),
            callback=on_tags_edit,
        )

    async def _set_categories_for_selected_books(self) -> None:
        """P4.23：批量设置分类，统一走通用预览 + ``_run_batch``。"""
        t = get_global_i18n().t
        paths = self.selected_books.selected_paths()
        if not paths:
            self.notify(t("common.no_book_selected"), severity="warning")
            return

        def on_categories(categories: Optional[List[str]]) -> None:
            if categories is None:
                return
            preview = batch_preview_items(t("common.batch_set_categories"), paths,
                                          before="", after=", ".join(categories))

            def worker(context: TaskContext, targets: Tuple[str, ...]) -> int:
                context.checkpoint()
                count = self.bookshelf.batch_set_categories(list(targets), categories)
                logger.info("批量设置分类提交: paths=%s, categories=%s, updated=%s",
                            list(targets), categories, count)
                return count

            def on_done(job: TaskJob, value: Any) -> None:
                if job.status == TaskStatus.SUCCEEDED:
                    self.notify(t("common.categories_updated") + f" ({value or 0})",
                                severity="information")

            self._run_batch("set_categories", paths, worker, preview,
                            title=t("common.batch_set_categories"), on_done=on_done)

        picker_kwargs = {}
        if len(self.selected_books) == 1:
            book_path = next(iter(self.selected_books))
            book = self.bookshelf.get_book(book_path)
            if book is None:
                book = next(
                    (b for b in self._all_books if b.path == book_path), None
                )
            if book is not None:
                picker_kwargs = {
                    "categories": book.categories,
                    "suggest_path": book.path,
                    "suggest_title": book.title,
                    "suggest_tags": book.tags,
                }
                logger.info(
                    "批量操作单选分类弹窗启用自动识别: path=%s, title=%s",
                    book.path, book.title,
                )

        self.app.push_screen(
            CategoryPickerDialog(self.theme_manager, **picker_kwargs),
            callback=on_categories,
        )

    def _convert_traditional_to_simplified(self) -> None:
        """为选中的书籍执行繁体转简体（P4.1：统一走 _run_batch）。"""
        t = get_global_i18n().t
        paths = self.selected_books.selected_paths()
        if not paths:
            self.notify(t("common.no_book_selected"), severity="warning")
            return
        preview = batch_preview_items(t("common.trad_to_simp"), paths,
                                      before="繁体", after="简体")

        def worker(context: TaskContext, targets: Tuple[str, ...]) -> int:
            context.checkpoint()
            context.update_progress(0, len(targets), t("batch_ops.batch_running"))
            count = self.bookshelf.batch_convert_traditional_to_simplified(list(targets))
            context.update_progress(len(targets), len(targets), t("batch_ops.batch_running"))
            return count

        def on_done(job: TaskJob, value: Any) -> None:
            if job.status == TaskStatus.SUCCEEDED:
                self.notify(t("batch_ops.books_converted", count=value or 0),
                            severity="information")

        self._run_batch("convert_traditional", paths, worker, preview,
                        title=t("batch_ops.convert_confirm"), on_done=on_done)

    def _typeset_selected_books(self) -> None:
        """按当前排版规则重排选中的 .txt 书籍内容（P4.3：后台化）。"""
        t = get_global_i18n().t
        paths = self.selected_books.selected_paths()
        if not paths:
            self.notify(t("common.no_book_selected"), severity="warning")
            return
        preview = batch_preview_items(t("batch_ops.shortcut_s"), paths,
                                      before="原排版", after="新排版", risk="medium")

        def worker(context: TaskContext, targets: Tuple[str, ...]) -> int:
            context.checkpoint()
            context.update_progress(0, len(targets), t("batch_ops.batch_running"))
            count = self.bookshelf.batch_typeset_books(list(targets))
            context.update_progress(len(targets), len(targets), t("batch_ops.batch_running"))
            return count

        def on_done(job: TaskJob, value: Any) -> None:
            if job.status == TaskStatus.SUCCEEDED:
                self.notify(t("batch_ops.books_typeset", count=value or 0),
                            severity="information")

        self._run_batch("typeset", paths, worker, preview,
                        title=t("batch_ops.typeset_confirm"), on_done=on_done)

    def _clear_tags_for_selected_books(self) -> None:
        """清空选中书籍的标签（P4.4：后台化）。"""
        t = get_global_i18n().t
        paths = self.selected_books.selected_paths()
        if not paths:
            self.notify(t("common.no_book_selected"), severity="warning")
            return
        preview = batch_preview_items(t("common.clear_tags"), paths,
                                      before="有标签", after="无标签")

        def worker(context: TaskContext, targets: Tuple[str, ...]) -> int:
            context.checkpoint()
            context.update_progress(0, len(targets), t("batch_ops.batch_running"))
            count = self.bookshelf.batch_clear_tags(list(targets))
            context.update_progress(len(targets), len(targets), t("batch_ops.batch_running"))
            return count

        def on_done(job: TaskJob, value: Any) -> None:
            if job.status == TaskStatus.SUCCEEDED:
                self.notify(t("batch_ops.books_tags_cleared", count=value or 0),
                            severity="information")

        self._run_batch("clear_tags", paths, worker, preview,
                        title=t("batch_ops.clear_tags_confirm"), on_done=on_done)

    def _remove_missing_books(self) -> None:
        """扫描并清理文件已缺失的书籍（P4.5：后台化）。"""
        t = get_global_i18n().t
        # 预览阶段不做全库 stat 扫描，避免大库在 UI 线程卡顿；实际核验与
        # 删除都由 Bookshelf 的单一入口在后台线程完成。
        preview = batch_preview_items(t("batch_ops.shortcut_R"), ("(全库扫描)",),
                                      before="待核验", after="移除失效记录",
                                      risk="medium")

        def worker(context: TaskContext, targets: Tuple[str, ...]) -> Any:
            context.checkpoint()
            context.update_progress(0, 1, t("batch_ops.remove_missing_processing"))
            result = self.bookshelf.verify_and_remove_missing_books()
            context.update_progress(1, 1, t("batch_ops.batch_running"))
            return result

        def on_done(job: TaskJob, value: Any) -> None:
            if job.status != TaskStatus.SUCCEEDED:
                return
            count = value[0] if isinstance(value, tuple) else 0
            # P4.12：把 Bookshelf 建的统一批次 id 回传给 U 键撤销入口，
            # 使清理缺失也能整批恢复（原来只 notify 计数，按 U 会走 no_undo）。
            # 清理 0 本时 begin 仍会建空批次，不能覆盖上一次可撤销的批次；
            # 有删除却拿不到 op_id 时清空，避免 U 键撤销到过期批次。
            if count:
                self._last_recycle_batch_id = getattr(
                    self.bookshelf, "_last_operation_id", None
                )
                self.notify(t("batch_ops.remove_missing_completed", count=count),
                            severity="information")
            else:
                self.notify(t("batch_ops.remove_missing_no_books"),
                            severity="information")

        self._run_batch("remove_missing", (), worker, preview,
                        title=t("batch_ops.remove_missing_confirm"),
                        on_done=on_done, clear_selection=False,
                        allow_empty_paths=True)


    def _perform_search(self) -> None:
        """执行搜索操作"""
        # 用户手动搜索时退出 T 键的同类精确匹配模式
        self._similar_search_core = ""
        # 获取搜索关键词
        search_input = self.query_one("#search-input-field", Input)
        self._search_keyword = search_input.value.strip()
        
        # 获取文件格式筛选
        format_select = self.query_one("#search-format-filter", Select)
        # 规避 NoSelection/None：统一为 "all"
        value = getattr(format_select, "value", None)
        try:
            # Textual Select 的 NoSelection 可能没有可比性，转字符串判断
            is_valid = isinstance(value, str) and value != ""
        except Exception:
            is_valid = False
        self._selected_format = value if is_valid else "all"
        
        # 获取作者筛选
        author_select = self.query_one("#search-author-filter", Select)
        # 规避 NoSelection/None：统一为 "all"
        author_value = getattr(author_select, "value", None)
        try:
            # Textual Select 的 NoSelection 可能没有可比性，转字符串判断
            author_is_valid = isinstance(author_value, str) and author_value != ""
        except Exception:
            author_is_valid = False
        self._selected_author = author_value if author_is_valid else "all"
        
        # 重置到第一页并重新加载书籍
        self._current_page = 1
        self._load_books()
    
    @on(Input.Submitted, "#search-input-field")
    def on_search_input_submitted(self) -> None:
        """搜索输入框回车提交"""
        self._perform_search()
    
    @on(Select.Changed, "#search-format-filter")
    def on_format_filter_changed(self, event: Select.Changed) -> None:
        """文件格式筛选器变化时自动搜索"""
        # 规避 NoSelection/None：统一为 "all"
        value = getattr(event.select, "value", None)
        is_valid = isinstance(value, str) and value != ""
        self._selected_format = value if is_valid else "all"
        self._current_page = 1
        self._load_books()
    
    def _clear_table_selection(self) -> None:
        """清除表格的视觉选中状态"""
        table = self.query_one("#batch-ops-table", DataTable)

        # 直接按列键定位选中列，不再依赖它位于表格末尾
        column_key = "selected"

        # 更新所有行的选中状态为未选中
        for row_index, row_key in enumerate(table.rows.keys()):
            table.update_cell(row_key, column_key, "□")
        
        # 清除DataTable的选中状态
        # 注意：不需要强制设置光标到第一行，保持当前光标位置
    
    def _update_table_selection(self) -> None:
        """更新表格中的选中状态显示"""
        table = self.query_one("#batch-ops-table", DataTable)

        # 直接按列键定位选中列，不再依赖它位于表格末尾
        column_key = "selected"
        
        # 更新所有行的选中状态
        for row_index, row_key in enumerate(table.rows.keys()):
            # RowKey 必须取 .value，str(row_key) 只是对象 repr
            book_path = str(row_key.value) if hasattr(row_key, 'value') and row_key.value else str(row_key)
            
            # 根据选中状态更新显示
            if book_path in self.selected_books:
                try:
                    table.update_cell(row_key, column_key, "✓")
                except Exception:
                    # 如果更新失败，继续处理其他行
                    continue
            else:
                try:
                    table.update_cell(row_key, column_key, "□")
                except Exception:
                    # 如果更新失败，继续处理其他行
                    continue
    
    def _move_to_position(self, target_position: int) -> None:
        """将当前光标所在的项移动到指定位置"""
        try:
            # 获取当前表格
            table = self.query_one("#batch-ops-table", DataTable)
            cursor_row = table.cursor_row
            
            if cursor_row is None or cursor_row < 0:
                self.notify("请先选择要移动的行", severity="warning")
                return
            
            # 获取当前光标所在行的书籍路径
            row_keys = list(table.rows.keys())
            row_key = row_keys[cursor_row]
            if hasattr(row_key, 'value') and row_key.value:
                current_book_path = str(row_key.value)
            else:
                current_book_path = str(row_key)
            
            # 检查选中项数量
            selected_count = len(self.selected_books)
            
            # 如果没有选中项，提示用户
            if selected_count == 0:
                self.notify("请先选择要排序的项目", severity="warning")
                return
            
            # 检查当前项是否为选中项
            if current_book_path not in self.selected_books:
                self.notify("只能对选中项进行排序", severity="warning")
                return
            
            # 获取当前显示的所有书籍路径（所有搜索结果，不仅仅是当前页）
            all_books = self.bookshelf.get_all_books()
            filtered_books = self._filter_books(all_books)
            current_display_paths = [book.path for book in filtered_books]
            current_display_set = set(current_display_paths)
            
            # 如果排序列表为空，初始化排序列表为当前显示书籍的顺序
            if not self._sorted_books:
                self._sorted_books = current_display_paths.copy()
            
            # 确保排序列表只包含当前显示的书籍
            filtered_sorted_books = [path for path in self._sorted_books if path in current_display_set]
            
            # 获取当前项在排序列表中的位置
            current_index = filtered_sorted_books.index(current_book_path)
            
            # 如果目标位置超出选中项数量，调整到末尾
            if target_position >= selected_count:
                target_position = selected_count - 1
                self.notify(f"选中项只有{selected_count}个，已移动到末尾", severity="warning")
            
            # 获取所有选中项在排序列表中的位置
            selected_indices = []
            for path in self.selected_books:
                if path in filtered_sorted_books:
                    selected_indices.append(filtered_sorted_books.index(path))
            
            # 按照选中项在排序列表中的顺序重新排列
            selected_items_in_order = []
            for index in sorted(selected_indices):
                if index < len(filtered_sorted_books):
                    selected_items_in_order.append(filtered_sorted_books[index])
            
            # 如果当前项不在选中项列表中，添加它
            if current_book_path not in selected_items_in_order:
                selected_items_in_order.append(current_book_path)
            
            # 找到当前项在选中项列表中的位置
            current_selected_index = selected_items_in_order.index(current_book_path)
            
            # 从选中项列表中移除当前项
            selected_items_in_order.pop(current_selected_index)
            
            # 将当前项插入到目标位置
            selected_items_in_order.insert(target_position, current_book_path)
            
            # 重建完整的排序列表：保持非选中项的相对位置，只调整选中项的顺序
            new_sorted_books = []
            selected_iter = iter(selected_items_in_order)
            
            for path in filtered_sorted_books:
                if path in self.selected_books or path == current_book_path:
                    # 使用选中项中的下一个项
                    try:
                        next_selected_item = next(selected_iter)
                        new_sorted_books.append(next_selected_item)
                    except StopIteration:
                        # 如果已经没有更多选中项，保持原顺序
                        new_sorted_books.append(path)
                else:
                    # 保持非选中项不变
                    new_sorted_books.append(path)
            
            # 更新排序列表
            self._sorted_books = new_sorted_books
            
            # 保存当前选中的书籍路径
            saved_selected_books = self.selected_books.copy()
            
            # 重新加载书籍列表以反映排序变化
            self._load_books()
            
            # 恢复选中状态
            self.selected_books = saved_selected_books
            
            # 强制重新渲染表格以确保选中状态正确显示
            self._refresh_table()
            
            # 计算移动后当前项的新页码
            new_index = self._sorted_books.index(current_book_path)
            new_page = (new_index // self._books_per_page) + 1
            
            # 如果移动到其他页，跳转到对应页
            if new_page != self._current_page:
                self._current_page = new_page
                self._load_books()
                # 恢复选中状态
                self.selected_books = saved_selected_books
                self._refresh_table()
            
            # 恢复光标位置到移动后的书籍
            for i, row_key in enumerate(table.rows.keys()):
                if hasattr(row_key, 'value') and row_key.value:
                    row_book_path = str(row_key.value)
                else:
                    row_book_path = str(row_key)
                
                if row_book_path == current_book_path:
                    table.move_cursor(row=i)
                    break
            
            # 显示成功信息
            display_position = target_position + 1
            if display_position == 10:
                display_key = "0"
            else:
                display_key = str(display_position)
            self.notify(f"已移动到选中项的第 {display_key} 位", severity="information")
            
        except Exception as e:
            logger.error(f"移动到指定位置失败: {e}")
            self.notify("移动失败", severity="error")
    
    def _move_cursor_to_position(self, target_position: int) -> None:
        """将光标移动到当前页的指定行"""
        try:
            # 获取表格
            table = self.query_one("#batch-ops-table", DataTable)
            
            # 计算当前页的实际行数
            current_page_rows = len(table.rows)
            
            # 检查目标位置是否超出当前页的行数
            if target_position >= current_page_rows:
                self.notify(f"当前页只有{current_page_rows}行，已移动到末尾", severity="warning")
                target_position = current_page_rows - 1
            
            # 移动光标到目标行
            if hasattr(table, 'move_cursor'):
                table.move_cursor(row=target_position)
            else:
                # 使用键盘操作来移动光标
                # 先将光标移动到第一行
                while table.cursor_row > 0:
                    table.action_cursor_up()
                # 然后向下移动到目标位置
                for _ in range(target_position):
                    table.action_cursor_down()
            
            # 确保表格获得焦点
            table.focus()
            
            # 显示成功信息
            display_position = target_position + 1
            if display_position == 10:
                display_key = "0"
            else:
                display_key = str(display_position)
            self.notify(f"光标已移动到第 {display_key} 行", severity="information")
            
        except Exception as e:
            logger.error(f"移动光标失败: {e}")
            self.notify("移动光标失败", severity="error")
    
    def _move_selected_book_up(self) -> None:
        """将选中的书籍上移一位，优先使用光标所在行，若无光标则使用第一个选中的书籍"""
        # 1. 验证是否有选中的书籍数据
        if not self.selected_books:
            self.notify(get_global_i18n().t("common.no_book_selected"), severity="warning")
            return
        
        # 获取当前表格
        table = self.query_one("#batch-ops-table", DataTable)
        
        # 获取当前光标位置
        current_row_index = getattr(table, 'cursor_row', None)
        
        # 初始化书籍路径
        book_path = None
        
        # 如果有光标位置且光标所在行被选中，使用光标所在行
        if current_row_index is not None and current_row_index >= 0 and current_row_index < len(table.rows):
            row_keys = list(table.rows.keys())
            row_key = row_keys[current_row_index]
            # 从行键中提取书籍路径，兼容不同格式的行键
            cursor_book_path = str(row_key)
            if hasattr(row_key, 'value') and row_key.value:
                cursor_book_path = str(row_key.value)
            
            # 如果光标所在行被选中，使用它
            if cursor_book_path in self.selected_books:
                book_path = cursor_book_path
        
        # 如果没有有效的书籍路径（光标行未被选中或无效），使用第一个选中的书籍
        if not book_path:
            # 尝试找到第一个选中的书籍在当前显示列表中的位置
            for path in self.selected_books:
                # 检查该书籍是否在当前显示列表中
                for i, row_key in enumerate(table.rows.keys()):
                    # 从行键中提取书籍路径，兼容不同格式的行键
                    row_key_path = str(row_key)
                    if hasattr(row_key, 'value') and row_key.value:
                        row_key_path = str(row_key.value)
                    
                    if row_key_path == path:
                        current_row_index = i
                        book_path = path
                        break
                if book_path:
                    break
        
        if not book_path:
            self.notify("请先选择书籍或点击一行", severity="warning")
            return
        
        # 2. 获取当前显示的书籍路径（所有搜索结果，不仅仅是当前页）
        all_books = self.bookshelf.get_all_books()
        filtered_books = self._filter_books(all_books)
        current_display_paths = [book.path for book in filtered_books]
        current_display_set = set(current_display_paths)
        
        # 如果排序列表为空，初始化排序列表为当前显示书籍的顺序
        if not self._sorted_books:
            self._sorted_books = current_display_paths.copy()
        
        # 确保排序列表只包含当前显示的书籍
        filtered_sorted_books = [path for path in self._sorted_books if path in current_display_set]
        
        # 获取当前光标所在书籍在排序列表中的位置
        if book_path not in filtered_sorted_books:
            # 如果书籍不在排序列表中，添加到末尾
            filtered_sorted_books.append(book_path)
            current_index = len(filtered_sorted_books) - 1
        else:
            current_index = filtered_sorted_books.index(book_path)
        
        # 检查是否能够上移（不在最前面）
        if current_index == 0:
            self.notify(get_global_i18n().t("batch_ops.books_already_at_top"), severity="warning")
            return
        
        # 保存当前选中的书籍路径
        saved_selected_books = self.selected_books.copy()
        
        # 交换当前书籍和上一本书籍的位置
        filtered_sorted_books[current_index], filtered_sorted_books[current_index - 1] = \
            filtered_sorted_books[current_index - 1], filtered_sorted_books[current_index]
        
        # 更新排序列表
        self._sorted_books = filtered_sorted_books
        
        # 重新加载书籍列表以反映排序变化
        self._load_books()
        
        # 恢复选中状态
        self.selected_books = saved_selected_books
        
        # 强制重新渲染表格以确保选中状态正确显示
        self._refresh_table()
        
        # 更新状态信息
        self._update_status()
        
        self.notify(get_global_i18n().t("batch_ops.books_moved_up"), severity="information")
    
    def _move_selected_book_down(self) -> None:
        """将选中的书籍下移一位，优先使用光标所在行，若无光标则使用第一个选中的书籍"""
        # 1. 验证是否有选中的书籍数据
        if not self.selected_books:
            self.notify(get_global_i18n().t("common.no_book_selected"), severity="warning")
            return
        
        # 获取当前表格
        table = self.query_one("#batch-ops-table", DataTable)
        
        # 获取当前光标位置
        current_row_index = getattr(table, 'cursor_row', None)
        
        # 初始化书籍路径
        book_path = None
        
        # 如果有光标位置且光标所在行被选中，使用光标所在行
        if current_row_index is not None and current_row_index >= 0 and current_row_index < len(table.rows):
            row_keys = list(table.rows.keys())
            row_key = row_keys[current_row_index]
            # 从行键中提取书籍路径，兼容不同格式的行键
            cursor_book_path = str(row_key)
            if hasattr(row_key, 'value') and row_key.value:
                cursor_book_path = str(row_key.value)
            
            # 如果光标所在行被选中，使用它
            if cursor_book_path in self.selected_books:
                book_path = cursor_book_path
        
        # 如果没有有效的书籍路径（光标行未被选中或无效），使用第一个选中的书籍
        if not book_path:
            # 尝试找到第一个选中的书籍在当前显示列表中的位置
            for path in self.selected_books:
                # 检查该书籍是否在当前显示列表中
                for i, row_key in enumerate(table.rows.keys()):
                    # 从行键中提取书籍路径，兼容不同格式的行键
                    row_key_path = str(row_key)
                    if hasattr(row_key, 'value') and row_key.value:
                        row_key_path = str(row_key.value)
                    
                    if row_key_path == path:
                        current_row_index = i
                        book_path = path
                        break
                if book_path:
                    break
        
        if not book_path:
            self.notify("请先选择书籍或点击一行", severity="warning")
            return
        
        # 2. 获取当前显示的书籍路径（所有搜索结果，不仅仅是当前页）
        all_books = self.bookshelf.get_all_books()
        filtered_books = self._filter_books(all_books)
        current_display_paths = [book.path for book in filtered_books]
        current_display_set = set(current_display_paths)
        
        # 如果排序列表为空，初始化排序列表为当前显示书籍的顺序
        if not self._sorted_books:
            self._sorted_books = current_display_paths.copy()
        
        # 确保排序列表只包含当前显示的书籍
        filtered_sorted_books = [path for path in self._sorted_books if path in current_display_set]
        
        # 获取当前光标所在书籍在排序列表中的位置
        if book_path not in filtered_sorted_books:
            # 如果书籍不在排序列表中，添加到末尾
            filtered_sorted_books.append(book_path)
            current_index = len(filtered_sorted_books) - 1
        else:
            current_index = filtered_sorted_books.index(book_path)
        
        # 检查是否能够下移（不在最后面）
        if current_index == len(filtered_sorted_books) - 1:
            self.notify(get_global_i18n().t("batch_ops.books_already_at_bottom"), severity="warning")
            return
        
        # 保存当前选中的书籍路径
        saved_selected_books = self.selected_books.copy()
        
        # 交换当前书籍和下一本书籍的位置
        filtered_sorted_books[current_index], filtered_sorted_books[current_index + 1] = \
            filtered_sorted_books[current_index + 1], filtered_sorted_books[current_index]
        
        # 更新排序列表
        self._sorted_books = filtered_sorted_books
        
        # 重新加载书籍列表以反映排序变化
        self._load_books()
        
        # 恢复选中状态
        self.selected_books = saved_selected_books
        
        # 强制重新渲染表格以确保选中状态正确显示
        self._refresh_table()
        
        # 更新状态信息
        self._update_status()
        
        self.notify(get_global_i18n().t("batch_ops.books_moved_down"), severity="information")
    
    def _resolve_merge_sites(
        self, book_paths: List[str]
    ) -> Tuple[Dict[int, Dict[str, Any]], List[int], Optional[int]]:
        """解析待合并书籍的来源网站。

        优先使用 crawl_history 反查出的 site_id；查不到时再用作者名匹配 novel_sites.name。
        "未知作者"只是占位符，不代表任何网站，不参与匹配。

        Returns:
            (网站字典, 去重后的网站 ID 列表, 默认网站 ID)
        """
        db = getattr(self.bookshelf, "db_manager", None)
        if not db:
            return {}, [], None

        sites_by_id: Dict[int, Dict[str, Any]] = {}
        try:
            for site in db.get_novel_sites() or []:
                if site.get("id") is not None:
                    sites_by_id[int(site["id"])] = site
        except Exception as e:
            logger.debug(f"读取书籍网站配置失败: {e}")
            return {}, [], None
        if not sites_by_id:
            return {}, [], None

        by_name = {
            (site.get("name") or "").strip(): site
            for site in sites_by_id.values()
            if (site.get("name") or "").strip()
        }

        try:
            source_map = db.get_crawl_history_source_map(book_paths) or {}
        except Exception as e:
            logger.debug(f"反查爬取历史来源失败: {e}")
            source_map = {}

        path_to_site: Dict[str, int] = {}
        for path in book_paths:
            site_id: Optional[int] = None
            record = source_map.get(os.path.abspath(path)) or {}
            raw_id = record.get("site_id")
            if raw_id is not None:
                try:
                    candidate = int(raw_id)
                    if candidate in sites_by_id:
                        site_id = candidate
                except (TypeError, ValueError):
                    pass

            if site_id is None:
                try:
                    book = self.bookshelf.get_book(path)
                except Exception:
                    book = None
                author = (getattr(book, "author", "") or "").strip() if book else ""
                if author and author.lower() not in UNKNOWN_AUTHORS and author in by_name:
                    site_id = int(by_name[author]["id"])

            if site_id is not None:
                path_to_site[path] = site_id

        counts: Dict[int, int] = {}
        ordered: List[int] = []
        for path in book_paths:
            site_id = path_to_site.get(path)
            if site_id is None:
                continue
            counts[site_id] = counts.get(site_id, 0) + 1
            if site_id not in ordered:
                ordered.append(site_id)

        default_id = sorted(ordered, key=lambda sid: counts[sid], reverse=True)[0] if ordered else None
        return sites_by_id, ordered, default_id

    def _merge_selected_books(self) -> None:
        """合并选中的书籍（P4.7：写操作统一走 _run_batch）"""
        if not self.selected_books:
            self.notify(get_global_i18n().t("common.no_book_selected"), severity="warning")
            return
        
        if len(self.selected_books) < 2:
            self.notify(get_global_i18n().t("batch_ops.merge_need_at_least_two"), severity="warning")
            return
        
        # 获取排序后的书籍路径（如果用户进行了排序）
        if self._sorted_books:
            # 只保留选中的书籍并按排序顺序排列
            books_to_merge = [path for path in self._sorted_books if path in self.selected_books]
        else:
            # 如果没有排序，使用原始选中顺序
            books_to_merge = list(self.selected_books)
        
        t = get_global_i18n().t
        sites_by_id, site_ids, default_site_id = self._resolve_merge_sites(books_to_merge)
        
        def execute_merge(title: str, author: str, site_id: Optional[int], new_tags: Optional[str]) -> None:
            """执行合并；确定了书籍网站时补写一条对应网站的爬取历史（P4.7）。"""
            app = self.app  # UI 线程捕获，供静默去重暂停/恢复在终态复用

            def pause_dedup() -> None:
                # 真正开始合并时才暂停静默去重，取消输入对话框/预览不会误暂停
                try:
                    from src.core.idle_auto_dedup_manager import pause_idle_auto_dedup
                    if pause_idle_auto_dedup(app):
                        self.notify("已暂停静默去重，合并完成后自动继续", timeout=4)
                except Exception:
                    pass

            def resume_dedup() -> None:
                try:
                    from src.core.idle_auto_dedup_manager import resume_idle_auto_dedup
                    resume_idle_auto_dedup(app)
                except Exception:
                    pass

            def worker(context: TaskContext, targets: Tuple[str, ...]) -> Dict[str, Any]:
                # 取消后不允许写任何文件或 DB：首个 checkpoint 在所有写入之前
                context.checkpoint()
                from src.core.recycle_bin import OP_MERGE, get_recycle_bin

                batch_id = get_recycle_bin(self.bookshelf.db_manager).create_batch(
                    OP_MERGE, f"合并为 {title}"
                )
                new_book = self.bookshelf.merge_books(
                    list(targets), title, author,
                    new_tags.strip() if new_tags else "",
                    batch_id=batch_id, operation=OP_MERGE, site_id=site_id,
                )
                if new_book and site_id:
                    try:
                        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                        self.bookshelf.db_manager.add_crawl_history(
                            site_id=site_id,
                            novel_id=f"merged_{timestamp}",
                            novel_title=title,
                            status="success",
                            file_path=new_book.path,
                            error_message="",
                            # 合并产物必为多章节书籍（ID 为 merged_ 前缀），
                            # 不传会被 add_crawl_history 默认成「短篇」。
                            book_type="多章节",
                        )
                    except Exception as e:
                        logger.error(f"写入合并爬取历史失败 [{title}]: {e}")
                context.update_progress(1, 1, t("batch_ops.batch_running"))
                return {"new_book": new_book, "batch_id": batch_id}

            def on_done(job: TaskJob, value: Any) -> None:
                if job.status != TaskStatus.SUCCEEDED:
                    return
                new_book = value.get("new_book") if isinstance(value, dict) else None
                if new_book:
                    self._last_recycle_batch_id = value["batch_id"]
                    self.notify(t("batch_ops.merge_success", title=title), severity="information")
                    self.notify(t("recycle_bin.undo_hint"), severity="information", timeout=6)
                    self._sorted_books.clear()
                else:
                    self.notify(t("batch_ops.merge_failed"), severity="error")

            preview = batch_preview_items(t("batch_ops.merge"), books_to_merge,
                                          before="源文件", after=f"合并为 {title}", risk="high")
            preview.append(PreviewItem(t("batch_ops.merge"), title, "",
                                       f"作者 {author or '未指定'}", "medium"))
            self._run_batch(
                "merge_selected", books_to_merge, worker, preview,
                title=t("batch_ops.merge_confirm"), on_done=on_done,
                on_start=pause_dedup, on_finally=resume_dedup,
            )

        # 弹出输入对话框获取新书籍标题
        def on_title_input(new_title: Optional[str]) -> None:
            if not new_title or not new_title.strip():
                self.notify(t("batch_ops.merge_title_required"), severity="warning")
                return
            title = new_title.strip()
            
            def ask_tags(author: str, site_id: Optional[int]) -> None:
                def on_tags_input(new_tags: Optional[str]) -> None:
                    execute_merge(title, author, site_id, new_tags)
                
                self.app.push_screen(
                    BatchInputDialog(
                        t("batch_ops.merge_enter_tags"),
                        t("batch_ops.merge_tags_placeholder"),
                        t("batch_ops.merge_tags_description"),
                    ),
                    callback=on_tags_input,
                )
            
            # 只有一个书籍网站：直接把作者设为该网站名，不再询问
            if len(site_ids) == 1:
                site_id = site_ids[0]
                site_name = (sites_by_id[site_id].get("name") or "").strip()
                self.notify(t("batch_ops.merge_site_auto", site=site_name), severity="information")
                ask_tags(site_name, site_id)
                return
            
            # 多个书籍网站：作者输入改为下拉框，由用户选择归入哪个网站
            if len(site_ids) > 1:
                options: List[Tuple[str, str]] = [
                    ((sites_by_id[sid].get("name") or f"site {sid}"), str(sid))
                    for sid in site_ids
                ]
                
                def on_site_input(value: Optional[str]) -> None:
                    if not value:
                        return
                    try:
                        chosen_id = int(value)
                    except (TypeError, ValueError):
                        self.notify(t("batch_ops.merge_failed"), severity="error")
                        return
                    chosen_name = (sites_by_id.get(chosen_id, {}).get("name") or "").strip()
                    ask_tags(chosen_name, chosen_id)
                
                self.app.push_screen(
                    BatchInputDialog(
                        t("dedup_merge.site_label"),
                        "",
                        t("dedup_merge.site_hint_multi"),
                        options=options,
                        default_value=str(default_site_id) if default_site_id is not None else None,
                    ),
                    callback=on_site_input,
                )
                return
            
            # 没有识别到书籍网站：沿用原来的手动输入作者
            def on_author_input(new_author: Optional[str]) -> None:
                ask_tags(new_author.strip() if new_author else "", None)
            
            self.app.push_screen(
                BatchInputDialog(
                    t("batch_ops.merge_enter_author"),
                    t("batch_ops.merge_author_placeholder"),
                    t("batch_ops.merge_author_description"),
                ),
                callback=on_author_input,
            )
        
        # 弹出标题输入对话框
        self.app.push_screen(
            BatchInputDialog(
                t("batch_ops.merge_enter_title"),
                t("batch_ops.merge_title_placeholder"),
                t("batch_ops.merge_description"),
            ),
            callback=on_title_input,
        )
    
    async def _find_duplicate_books(self) -> None:
        """查找重复书籍（使用智能V2引擎）"""
        # 只有真正走到这里才算启动了一次去重检测
        self._dedup_detection_active = True
        # 【关键】在主线程捕获 App 强引用，供后台检测线程的回调使用。
        # 原因：后台线程里 `self.app` 依赖 active_app ContextVar / 控件父链，
        # 一旦本弹窗被 dismiss（离页 / 关窗），父链断开且线程无 app 上下文，
        # 访问 self.app 会抛 NoActiveAppError，导致结果回调丢失。
        # 捕获的局部 app 与页面生命周期无关，只要 App 运行就有效。
        app = self.app
        try:
            from src.core.idle_auto_dedup_manager import mark_dialog_dedup_running
            mark_dialog_dedup_running(app, True)
            # 获取所有书籍
            all_books = self.bookshelf.get_all_books()
            
            if len(all_books) < 2:
                self._dedup_detection_active = False
                from src.core.idle_auto_dedup_manager import mark_dialog_dedup_running
                mark_dialog_dedup_running(self.app, False)
                self.notify(
                    get_global_i18n().t("duplicate_books.need_at_least_two"),
                    severity="warning"
                )
                return
            
            # 显示进度消息
            self.notify(
                get_global_i18n().t("duplicate_books.finding"),
                severity="information"
            )
            
            # 异步查找重复书籍（【2026-06-01 升级版】使用V3增强检测器）
            def find_duplicates_async():
                """异步查找重复书籍（V3检测器 - Ultra完整实现 + 智能优化）"""
                try:
                    # 【重要升级】使用SmartDuplicateDetectorV3
                    #
                    # 为什么选择V3而不是纯Ultra？
                    # 1. V3 = Ultra 100%兼容 + 增强功能
                    # 2. 完整实现Ultra的4级检测流程（哈希→SimHash→深度内容→文件名）
                    # 3. 解决Ultra的两个已知问题：
                    #    - 漏检：多尺度滑动窗口 + 更大采样量(30000字符) + 放宽阈值
                    #    - 空窗口：正确处理空结果，不弹窗只通知
                    # 4. 新增特性：
                    #    - TXT专用模式（自动过滤非txt）
                    #    - 多尺度包含关系检测（解决1-N章场景）
                    #    - 推荐删除功能正常工作
                    # 5. 接口100%兼容：find_duplicates(books, progress_callback, batch_callback)
                    # 6. batch_callback格式：((groups, batch_idx, total_batches, processing_remaining)
                    
                    from src.utils.book_duplicate_detector_v2 import SmartDuplicateDetectorV3
                    
                    import time as _time
                    _t0 = _time.time()
                    result = SmartDuplicateDetectorV3.find_duplicates(
                        all_books,
                        progress_callback=progress_callback,
                        batch_callback=batch_callback
                    )
                    _elapsed = _time.time() - _t0
                    
                    # 所有批次完成后，通知UI（忽略应用已退出的情况）
                    # 用主线程捕获的 app，不用 self.app（后台线程里弹窗可能已 dismiss）
                    try:
                        app.call_from_thread(self._on_all_batches_completed, result, _elapsed)
                    except BaseException as e:
                        logger.debug(f"批次完成回调排队失败（应用可能已退出）: {type(e).__name__}: {e}")
                    return result

                except Exception as e:
                    # 处理错误（忽略应用已退出的情况）
                    try:
                        app.call_from_thread(self._on_duplicate_search_error, e)
                    except BaseException as cb_err:
                        logger.debug(f"搜索错误回调排队失败（应用可能已退出）: {type(cb_err).__name__}: {cb_err}")
                    return None
            
            # 【已注释】V2批次回调函数（Ultra引擎不需要此回调）
            """
            def batch_callback_v2(batch_groups, phase_index, total_phases):
                pass
            """
            
            # Ultra引擎使用的标准格式批次回调
            def batch_callback(batch_groups, batch_index, total_batches, processing_remaining=True):
                """处理批次完成（兼容旧格式）"""
                logger.info(f"批回调被调用: 批次 {batch_index+1 if batch_index >= 0 else '初始'}, 找到 {len(batch_groups)} 组重复")
                
                # 用主线程捕获的 app 排队回调（后台线程里 self.app 会因弹窗
                # 已 dismiss / 无 active_app 上下文而抛 NoActiveAppError）。
                logger.info(f"准备显示重复结果: 批次 {batch_index+1 if batch_index >= 0 else '初始'}, 组数 {len(batch_groups)}")
                try:
                    app.call_from_thread(
                        self._show_duplicate_results,
                        batch_groups,
                        batch_index,
                        total_batches,
                        processing_remaining
                    )
                except BaseException as e:
                    # 诊断：排队结果回调失败时留痕，区分「回调入队失败 / 应用退出」
                    # 与「已入队但主线程被同步任务占住」。CancelledError 的 str 为空，
                    # 必须打印类型与堆栈才能识别（call_from_thread 内部 future.result()
                    # 在 loop 关闭 / 主线程不消费时抛 CancelledError）。
                    import traceback as _tb
                    logger.error(
                        f"排队显示重复结果回调失败: {type(e).__name__}: {e}\n"
                        f"{_tb.format_exc()}"
                    )
            
            # 用于存储已显示的重复组
            self._shown_duplicate_groups = []
            self._total_batches = 0
            self._current_batch = 0
            self._processing_remaining = False
            self._duplicate_dialog_created = False
            self._all_batches_completed = False  # 标记所有批次是否已完成
            # 本轮检测唯一标识：用于「结果对话框未打开时，通知 + 5 秒倒数 + 自动弹框」
            # 的防重复调度；对话框模式专属，静默去重不走此流程。
            import uuid as _uuid
            self._dedup_run_key = f"dedup-popup-{_uuid.uuid4().hex}"
            
            # 在后台线程中执行查找
            import asyncio
            loop = asyncio.get_event_loop()
            
            # 显示进度条的回调函数（兼容V2引擎的3参数格式）
            # P4.16：按时间节流（默认 200ms 一次），大库检测时避免每次回调都排队一次 UI 刷新
            from src.utils.book_duplicate_detector_v2 import should_emit_progress
            _last_progress_emit: List[Optional[float]] = [None]

            def progress_callback(current, total, message=""):
                """
                进度回调（兼容V1和V2引擎）
                
                V1格式: progress_callback(current, total)
                V2格式: progress_callback(current, total, message)
                """
                # P4.16：首帧与完成帧强制透传，其余帧 200ms 内最多刷新一次
                emit_at = should_emit_progress(
                    current, total, _last_progress_emit[0], time.monotonic()
                )
                if emit_at is None:
                    return
                _last_progress_emit[0] = emit_at
                # 确保进度百分比正确，限制在0-100之间
                progress_percent = min(int((current / total) * 100) if total > 0 else 0, 100)
                # 用主线程捕获的 app 排队；_show_duplicate_progress 内部有
                # is_mounted 保护，弹窗已关时安全跳过。
                try:
                    app.call_from_thread(
                        self._show_duplicate_progress,
                        current, total, progress_percent
                    )
                except BaseException:
                    pass
            
            # 在后台线程中启动重复检测，不阻塞主线程
            import threading
            duplicate_thread = threading.Thread(
                target=find_duplicates_async,
                daemon=True
            )
            duplicate_thread.start()
            
            # 注意：重复检测结果完全通过批回调处理，不在这里等待完成
            # 这样用户可以立即与第一批结果交互，而检测在后台继续运行
            
            # 立即返回，让UI保持响应
            return
            
        except Exception as e:
            # 启动阶段异常：实例级与 App 级标志一并清除，避免永久卡在「忙」
            self._dedup_detection_active = False
            from src.core.idle_auto_dedup_manager import mark_dialog_dedup_running
            mark_dialog_dedup_running(self.app, False)
            logger.error(f"查找重复书籍失败: {e}")
            self.notify(
                get_global_i18n().t("duplicate_books.find_failed"),
                severity="error"
            )
    
    def _on_batch_completed_v2(self, batch_groups: list, phase_name: str) -> None:
        """
        V2版本的批次完成处理（增强版）
        
        【新特性】：
        - 显示当前检测阶段名称
        - 提供更详细的进度信息
        - 支持实时结果更新
        """
        try:
            logger.info(f"🎯 V2批次完成: 阶段[{phase_name}]，发现 {len(batch_groups)} 组重复")
            
            # 将V2格式转换为旧格式以复用现有UI逻辑
            from src.utils.book_duplicate_detector_v2 import convert_to_old_format
            old_format_groups = convert_to_old_format(batch_groups)
            
            # 追加到已显示的列表
            if not hasattr(self, '_shown_duplicate_groups'):
                self._shown_duplicate_groups = []
            self._shown_duplicate_groups.extend(old_format_groups)
            
            # 显示结果（复用现有逻辑）
            self._show_duplicate_results(
                old_format_groups,
                batch_index=0,  # V2不使用批次索引
                total_batches=1,
                processing_remaining=True  # V2可能还有后续阶段
            )
            
            self._duplicate_dialog_created = True
            
        except Exception as e:
            logger.error(f"处理V2批次完成时出错: {e}")
    
    def _on_all_batches_completed(self, duplicate_groups, elapsed: float = None) -> None:
        """所有批次完成后的回调"""
        try:
            # 标记所有批次已完成
            self._all_batches_completed = True
            self._dedup_detection_active = False
            from src.core.idle_auto_dedup_manager import mark_dialog_dedup_running
            mark_dialog_dedup_running(self.app, False)
            
            # 【关键修复】合并所有阶段的结果（包括batch_callback中已添加的）
            all_results = list(self._shown_duplicate_groups) if hasattr(self, '_shown_duplicate_groups') else []
            
            # 去重（避免重复添加）
            seen_paths = set()
            unique_results = []
            for group in all_results:
                group_key = tuple(sorted([book.path for book in group.books]))
                if group_key not in seen_paths:
                    seen_paths.add(group_key)
                    unique_results.append(group)
            
            # 【关键修复】如果没有找到任何重复书籍，不弹窗！
            if not unique_results:
                self.notify(
                    get_global_i18n().t("duplicate_books.no_duplicates_found"),
                    severity="information"
                )
                
                # 【额外保护】只关闭仍停留在栈顶的去重结果子弹窗；
                # 若栈顶已回到批量操作弹窗，绝不能 pop，否则会误退回书库页面
                if getattr(self, '_duplicate_dialog_created', False):
                    try:
                        if isinstance(self.app.screen, DuplicateBooksDialog):
                            self.app.pop_screen()
                    except Exception as e:
                        logger.debug(f"关闭去重结果弹窗失败: {e}")
                return
            
            # 使用去重后的完整结果
            final_groups = unique_results
            
            # 【修复】只有当确实有重复结果时才创建对话框
            if not final_groups:
                # 二次确认：没有重复 → 不弹窗
                return
            
            # 如果没有打开对话框，创建一个显示所有结果的对话框
            # 这只在没有通过批回调创建对话框时才会发生
            # 同样按「对话框是否打开」判断：未打开 → 通知 + 5 秒倒数 + App 级自动弹；
            # 已打开 → 只提示完成，不通知倒数、不重复弹（避免打断用户当前操作）。
            dialog_is_open = _duplicate_dialog_is_open(self.app)
            if dialog_is_open:
                try:
                    self.app.notify(
                        get_global_i18n().t("duplicate_books.all_batches_completed"),
                        severity="information"
                    )
                except Exception as e:
                    logger.debug(f"推送完成通知失败（可忽略）: {e}")
            else:
                groups_snapshot = list(final_groups)
                theme_mgr = self.theme_manager

                def make_dialog() -> DuplicateBooksDialog:
                    return DuplicateBooksDialog(
                        theme_mgr, groups_snapshot, 0, len(groups_snapshot), False,
                        elapsed_seconds=elapsed
                    )

                def on_duplicate_dialog_closed(result: dict) -> None:
                    try:
                        if result.get("deleted", False):
                            self.app.notify(
                                get_global_i18n().t("duplicate_books.deleted_count", count=result.get("count", 0)),
                                severity="information"
                            )
                            if getattr(self, "is_mounted", False):
                                self._load_books()
                                self.selected_books.clear()
                                self._update_status()
                                self._mark_changed()
                    except Exception as e:
                        logger.debug(f"处理自动弹窗关闭结果失败（可忽略）: {e}")

                run_key = getattr(self, "_dedup_run_key", None) or "dedup-popup-default"
                schedule_duplicate_result_popup(
                    self.app, make_dialog, len(groups_snapshot), run_key,
                    on_closed=on_duplicate_dialog_closed,
                )
                self._duplicate_dialog_created = True
        except Exception as e:
            logger.error(f"处理所有批次完成时出错: {e}")
    
    def _on_duplicate_search_error(self, error) -> None:
        """重复搜索出错时的回调"""
        self._dedup_detection_active = False
        from src.core.idle_auto_dedup_manager import mark_dialog_dedup_running
        mark_dialog_dedup_running(self.app, False)
        logger.error(f"查找重复书籍失败: {error}")
        self.notify(
            get_global_i18n().t("duplicate_books.find_failed"),
            severity="error"
        )
    
    def _show_duplicate_progress(self, current: int, total: int, progress_percent: int) -> None:
        """显示查找重复书籍的进度
        
        Args:
            current: 当前进度值
            total: 总进度值
            progress_percent: 进度百分比
        """
        # 后台检测在用户离页后仍继续；此时批量弹窗已 dismiss，控件不在树中，
        # 刷新进度会 query_one 失败。直接跳过，检测本身不受影响。
        if not self.is_mounted:
            return
        # 重复检测使用3阶段算法，total是原始书籍数量的3倍
        # 需要将进度值转换为实际的书籍进度
        if total > 0:
            # 计算实际书籍数量
            actual_book_total = total // 3
            
            # 根据当前进度判断处于哪个阶段
            if current <= actual_book_total:
                # 第一阶段：哈希和文件名检测
                display_current = current
                display_total = actual_book_total
                # 使用简洁的阶段描述
                phase = "哈希和文件名检测" if self.i18n.current_locale == "zh_CN" else "Hash and Filename Detection"
                # 计算此阶段的百分比
                display_percent = int((current / actual_book_total) * 33)  # 第一阶段占33%
            elif current <= actual_book_total * 2:
                # 第二阶段：准备内容相似度检测
                display_current = current - actual_book_total  # 相对于第二阶段开始的位置
                display_total = actual_book_total
                # 使用简洁的阶段描述
                phase = "准备内容相似度检测" if self.i18n.current_locale == "zh_CN" else "Preparing Content Similarity Detection"
                # 计算此阶段的百分比
                phase_progress = int((display_current / actual_book_total) * 33)  # 第二阶段占33%
                display_percent = 33 + phase_progress  # 加上第一阶段的33%
            else:
                # 第三阶段：内容相似度检测
                # 在这个阶段，current是total*2 + processed_books_in_content
                display_current = current - actual_book_total * 2  # 相对于第三阶段开始的位置
                display_total = actual_book_total
                # 使用简洁的阶段描述
                phase = "内容相似度检测" if self.i18n.current_locale == "zh_CN" else "Content Similarity Detection"
                # 计算此阶段的百分比
                phase_progress = int((display_current / actual_book_total) * 34)  # 第三阶段占34%
                display_percent = 66 + phase_progress  # 加上前两个阶段的66%
                
                # 确保显示合理的当前值
                # 在第三阶段，我们显示实际处理的书籍数量，而不是比较次数
                if display_current > actual_book_total:
                    display_current = actual_book_total
            
            # 确保百分比在合理范围内
            display_percent = min(max(display_percent, 0), 100)
            
            # 构建状态文本 - 只显示百分比和阶段信息，不显示书籍数量
            # 使用语言包中的翻译，但去掉current/total部分
            base_text = get_global_i18n().t("duplicate_books.finding")
            status_text = f"{base_text} ({display_percent}%) [{phase}]"
        else:
            status_text = f"正在查找重复书籍: {current}/{total} ({progress_percent}%)"
        
        # 更新状态信息
        status_label = self.query_one("#batch-ops-status", Label)
        status_label.update(status_text)
    
    def _show_duplicate_results(self, batch_groups: List[DuplicateGroup], batch_index: int,
                            total_batches: int, processing_remaining: bool) -> None:
        """显示重复书籍结果（分批）

        Args:
            batch_groups: 当前批的重复组
            batch_index: 批次索引(-1表示初始批次,即哈希值或文件名相同的重复组)
            total_batches: 总批次数
            processing_remaining: 是否还有剩余批次需要处理
        """
        try:
            # 添加调试信息
            logger.info(f"_show_duplicate_results被调用: 批次 {batch_index+1 if batch_index >= 0 else '初始'}, 组数 {len(batch_groups)}")

            # 更新状态变量
            self._total_batches = total_batches
            # 批次索引为-1表示初始批次,显示为批次0
            self._current_batch = 0 if batch_index == -1 else batch_index + 1
            self._processing_remaining = processing_remaining
            
            # 将当前批的重复组添加到已显示列表，避免重复
            if not hasattr(self, '_shown_duplicate_groups'):
                self._shown_duplicate_groups = []
            
            # 检查并避免重复添加相同的重复组
            # 使用书籍路径集合来跟踪已添加的书籍
            if not hasattr(self, '_added_book_paths'):
                self._added_book_paths = set()
            
            # 只添加包含新书籍的重复组
            new_unique_groups = []
            for group in batch_groups:
                # 检查组中是否有未添加的书籍
                has_new_book = False
                for book in group.books:
                    if book.path not in self._added_book_paths:
                        has_new_book = True
                        break
                
                if has_new_book:
                    new_unique_groups.append(group)
                    # 添加组中所有书籍的路径到已添加集合
                    for book in group.books:
                        self._added_book_paths.add(book.path)
            
            # 只添加不重复的组
            self._shown_duplicate_groups.extend(new_unique_groups)
            batch_groups = new_unique_groups  # 更新batch_groups以只包含新组
            
            # ── 每批结果回来都判断一次：结果对话框当前是否打开 ──
            # 已打开：走消息更新它，不通知、不倒数、不重复弹；
            # 未打开（如按 ESC / 切页把它关了）：App 级调度「通知 + 5 秒倒数 + 自动弹」。
            # 静默去重不经过本方法，因此这套流程仅对话框模式才有。
            dialog_is_open = _duplicate_dialog_is_open(self.app)
            page_alive = bool(getattr(self, "is_mounted", False))

            if dialog_is_open:
                # 结果对话框已打开：无论批量页是否还在，都只更新它，
                # 不通知、不倒数、不重复弹框（避免打断用户当前操作）。
                if page_alive:
                    self.post_message(UpdateDuplicateGroupsMessage(
                        batch_groups, batch_index, total_batches, processing_remaining
                    ))
                else:
                    # 批量页已关闭但对话框仍开着 → 直接对对话框实例更新
                    try:
                        for screen in self.app.screen_stack:
                            if isinstance(screen, DuplicateBooksDialog):
                                screen.update_duplicate_groups(
                                    batch_groups, batch_index, total_batches, processing_remaining
                                )
                                break
                    except Exception as e:
                        logger.debug(f"更新已打开的去重对话框失败（可忽略）: {e}")
            elif self._shown_duplicate_groups:
                # 结果对话框未打开 → App 级调度「通知 + 5 秒倒数 + 自动弹框」。
                # 用闭包快照携带结果组与主题，不依赖批量页控件；弹框走 App 级屏幕栈。
                groups_snapshot = list(self._shown_duplicate_groups)
                cur_batch = self._current_batch
                tot_batches = self._total_batches
                proc_remaining = self._processing_remaining
                theme_mgr = self.theme_manager

                def make_dialog() -> DuplicateBooksDialog:
                    return DuplicateBooksDialog(
                        theme_mgr, groups_snapshot, cur_batch, tot_batches, proc_remaining
                    )

                def on_duplicate_dialog_closed(result: dict) -> None:
                    """自动弹窗关闭回调：删除书籍后刷新；页面已关闭则只发全局通知。"""
                    try:
                        if result.get("deleted", False):
                            deleted_count = result.get("count", 0)
                            self.app.notify(
                                get_global_i18n().t("duplicate_books.deleted_count", count=deleted_count),
                                severity="information",
                            )
                            if getattr(self, "is_mounted", False):
                                self._load_books()
                                self.selected_books.clear()
                                self._update_status()
                                self._mark_changed()
                    except Exception as e:
                        logger.debug(f"处理自动弹窗关闭结果失败（可忽略）: {e}")

                run_key = getattr(self, "_dedup_run_key", None) or "dedup-popup-default"
                schedule_duplicate_result_popup(
                    self.app, make_dialog, len(groups_snapshot), run_key,
                    on_closed=on_duplicate_dialog_closed,
                )
                self._duplicate_dialog_created = True
            
            # 显示通知
            if batch_groups:
                self.notify(
                    get_global_i18n().t("duplicate_books.batch_found",
                                        batch=batch_index+1, count=len(batch_groups)),
                    severity="information"
                )
            elif processing_remaining:
                self.notify(
                    get_global_i18n().t("duplicate_books.batch_no_duplicate_processing_next", batch=batch_index+1),
                    severity="information"
                )

        except Exception as e:
            logger.error(f"显示重复结果失败: {e}")

    def _open_log_viewer(self) -> None:
        """打开日志查看器弹窗（复用全局日志查看逻辑）。"""
        from src.ui.utils.log_viewer_utils import open_log_viewer

        status = open_log_viewer(self.app)
        t = get_global_i18n().t
        if status in ("memory", "file"):
            self.notify(f"📋 {t('crawler.log_viewer_opened')}")
        elif status == "missing":
            self.notify("Log file not found", severity="warning")
        elif status == "error":
            self.notify(f"❌ {t('crawler.open_log_viewer_failed')}")

