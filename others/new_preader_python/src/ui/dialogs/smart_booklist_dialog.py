"""智能书单对话框（N5 / P5.12）。

一个组件同时承载「保存当前筛选」与「列出 / 套用 / 删除书单」，读写统一走
P5.11 ``DatabaseManager`` 的 CRUD 入口，UI 不直接拼 SQL；dismiss 时把选中
书单（含已解析的 ``filters``）交回宿主套用。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, OptionList
from textual.widgets.option_list import Option

from src.locales.i18n_manager import get_global_i18n
from src.utils.logger import get_logger

logger = get_logger(__name__)


class SmartBooklistDialog(ModalScreen[Optional[Dict[str, Any]]]):
    """保存 / 套用智能书单；``focus`` 决定打开时聚焦名称输入还是书单列表。"""

    DEFAULT_CSS = """
    SmartBooklistDialog { align: center middle; }
    SmartBooklistDialog > Vertical {
        width: 70%; max-width: 80; height: auto; max-height: 80%;
        border: round $accent; background: $surface; padding: 1;
    }
    SmartBooklistDialog #smart-booklist-list { height: auto; max-height: 12; }
    SmartBooklistDialog Input { width: 1fr; height: 3; }
    SmartBooklistDialog Button { width: auto; }
    SmartBooklistDialog #smart-booklist-status { height: auto; }
    """

    BINDINGS = [("escape", "cancel", "取消")]

    def __init__(self, db_manager: Any, filters: Optional[Dict[str, str]] = None,
                 *, focus: str = "list") -> None:
        super().__init__()
        self.db_manager = db_manager
        self.current_filters = dict(filters or {})
        self.focus_target = focus
        self._rows: Dict[str, Dict[str, Any]] = {}

    def compose(self) -> ComposeResult:
        t = get_global_i18n().t
        with Vertical(id="smart-booklist-window"):
            yield Label(t("smart_booklist.title"), id="smart-booklist-title")
            yield Label(t("smart_booklist.save_section"), classes="smart-booklist-section")
            with Horizontal(classes="smart-booklist-row"):
                yield Input(placeholder=t("smart_booklist.name_placeholder"), id="smart-booklist-name")
                yield Button(t("smart_booklist.save_button"), id="smart-booklist-save", variant="primary")
            yield Label(t("smart_booklist.list_section"), classes="smart-booklist-section")
            yield OptionList(id="smart-booklist-list")
            yield Label("", id="smart-booklist-status")
            with Horizontal(id="smart-booklist-actions"):
                yield Button(t("smart_booklist.apply"), id="smart-booklist-apply", variant="primary")
                yield Button(t("smart_booklist.delete"), id="smart-booklist-delete")
                yield Button(t("smart_booklist.cancel"), id="smart-booklist-cancel")

    def on_mount(self) -> None:
        self._reload()
        if self.focus_target == "save":
            self.query_one("#smart-booklist-name", Input).focus()

    def _set_status(self, text: str) -> None:
        self.query_one("#smart-booklist-status", Label).update(text)

    def _reload(self) -> None:
        """从 DB 重新拉列表，保证保存/删除后界面与持久化状态一致。"""
        rows = self.db_manager.get_smart_booklists()
        option_list = self.query_one("#smart-booklist-list", OptionList)
        option_list.clear_options()
        for row in rows:
            option_list.add_option(Option(str(row["name"]), id=str(row["id"])))
        self._rows = {str(row["id"]): row for row in rows}
        if not rows:
            self._set_status(get_global_i18n().t("smart_booklist.empty"))
        else:
            self._set_status("")

    def _selected_id(self) -> Optional[str]:
        option_list = self.query_one("#smart-booklist-list", OptionList)
        index = option_list.highlighted
        if index is None:
            return None
        try:
            return str(option_list.get_option_at_index(index).id)
        except Exception:
            return None

    def _apply(self, option_id: Optional[str]) -> None:
        if option_id is None:
            self._set_status(get_global_i18n().t("smart_booklist.no_selection"))
            return
        row = self.db_manager.get_smart_booklist(int(option_id))
        if row is None:
            self._reload()
            self._set_status(get_global_i18n().t("smart_booklist.missing"))
            return
        self.dismiss(row)

    def _save(self) -> None:
        t = get_global_i18n().t
        name = self.query_one("#smart-booklist-name", Input).value
        new_id = self.db_manager.add_smart_booklist(name, self.current_filters)
        if new_id:
            self.query_one("#smart-booklist-name", Input).value = ""
            self._reload()
            self._set_status(f"{t('smart_booklist.saved')}{str(name).strip()}")
        else:
            self._set_status(t("smart_booklist.save_failed"))

    def _delete(self) -> None:
        t = get_global_i18n().t
        option_id = self._selected_id()
        if option_id is None:
            self._set_status(t("smart_booklist.no_selection"))
            return
        if self.db_manager.delete_smart_booklist(int(option_id)):
            self._reload()
            self._set_status(t("smart_booklist.deleted"))
        else:
            self._set_status(t("smart_booklist.delete_failed"))

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        """点击/回车书单条目即套用条件。"""
        self._apply(str(event.option_id))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "smart-booklist-save":
            self._save()
        elif event.button.id == "smart-booklist-apply":
            self._apply(self._selected_id())
        elif event.button.id == "smart-booklist-delete":
            self._delete()
        elif event.button.id == "smart-booklist-cancel":
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)
