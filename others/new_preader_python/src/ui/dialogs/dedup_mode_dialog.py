"""批量去重前置对话框：选择静默 / 非静默，或从暂存继续。"""

from typing import Optional

from textual.app import ComposeResult
from textual.containers import Container, Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Label, Header, Footer

from src.locales.i18n_manager import get_global_i18n
from src.themes.theme_manager import ThemeManager
from src.ui.styles.universal_style_isolation import apply_universal_style_isolation
from src.utils import dedup_staging


class DedupModeDialog(ModalScreen[Optional[str]]):
    """让用户选择去重方式，并提供上次暂存的处理入口。

    Returns:
        "silent"：后台静默检测并暂存结果；
        "normal"：沿用当前的重复书籍对话框逐组处理；
        "resume"：从上次暂存继续；
        None：取消。
    """

    CSS_PATH = "../styles/dedup_mode_dialog.tcss"
    BINDINGS = [
        ("escape", "cancel", get_global_i18n().t("common.cancel")),
        ("q", "cancel", get_global_i18n().t("common.cancel")),
        ("g", "resume_dedup", get_global_i18n().t("duplicate_books.resume_dedup")),
        ("c", "clear_staging", get_global_i18n().t("duplicate_books.discard_staging")),
        ("s", "silent_dedup", get_global_i18n().t("duplicate_books.silent_mode_silent")),
        ("o", "normal_dedup", get_global_i18n().t("duplicate_books.silent_mode_normal")),
    ]

    def __init__(self, theme_manager: ThemeManager) -> None:
        super().__init__()
        self.theme_manager = theme_manager

    def compose(self) -> ComposeResult:
        t = get_global_i18n().t
        yield Header()
        yield Container(
            Vertical(
                Label(t("duplicate_books.silent_mode_title"), id="dedup-mode-title", classes="section-title"),
                Label(t("duplicate_books.silent_mode_description"), id="dedup-mode-description"),
                Label("", id="dedup-mode-staging-info", classes="hidden"),
                Horizontal(
                    # Button(
                    #     t("duplicate_books.resume_dedup"),
                    #     id="dedup-resume-btn",
                    #     variant="success",
                    #     classes="hidden",
                    # ),
                    # Button(
                    #     t("duplicate_books.discard_staging"),
                    #     id="dedup-clear-btn",
                    #     classes="hidden",
                    # ),
                    id="dedup-mode-staging-buttons",
                ),
                Horizontal(
                    Button(t("duplicate_books.resume_dedup"), id="dedup-resume-btn", variant="success", classes="hidden"),
                    Button(t("duplicate_books.discard_staging"), id="dedup-clear-btn", classes="hidden"),
                    Button(t("duplicate_books.silent_mode_silent"), id="dedup-silent-btn", variant="warning"),
                    Button(t("duplicate_books.silent_mode_normal"), id="dedup-normal-btn", variant="primary"),
                    Button(t("common.cancel"), id="dedup-cancel-btn"),
                    id="dedup-mode-buttons", classes="btn-row",
                ),
                id="dedup-mode-container",
            ),
            id="dedup-mode-contain",
        )
        yield Footer()

    def on_mount(self) -> None:
        apply_universal_style_isolation(self)
        self.theme_manager.apply_theme_to_screen(self)
        self._refresh_staging()
        try:
            self.query_one("#dedup-normal-btn", Button).focus()
        except Exception:
            pass

    def _refresh_staging(self) -> None:
        """按当前暂存状态显示/隐藏「继续上次去重」「清除暂存」"""
        summary = dedup_staging.staging_summary()
        t = get_global_i18n().t
        try:
            info = self.query_one("#dedup-mode-staging-info", Label)
            if summary:
                info.update(t(
                    "duplicate_books.staging_hint",
                    count=summary["count"],
                    saved_at=summary["saved_at"],
                ))
                info.remove_class("hidden")
            else:
                info.add_class("hidden")
        except Exception:
            pass

        for btn_id in ("#dedup-resume-btn", "#dedup-clear-btn"):
            try:
                btn = self.query_one(btn_id, Button)
                if summary:
                    btn.remove_class("hidden")
                else:
                    btn.add_class("hidden")
            except Exception:
                pass

    def action_cancel(self) -> None:
        self.dismiss(None)

    def action_silent_dedup(self) -> None:
        self.dismiss("silent")

    def action_normal_dedup(self) -> None:
        self.dismiss("normal")

    def action_resume_dedup(self) -> None:
        if not dedup_staging.staging_summary():
            self.notify(
                get_global_i18n().t("duplicate_books.staging_none"),
                severity="warning",
                timeout=3,
            )
            return
        self.dismiss("resume")

    def action_clear_staging(self) -> None:
        if not dedup_staging.staging_summary():
            self.notify(
                get_global_i18n().t("duplicate_books.staging_none"),
                severity="warning",
                timeout=3,
            )
            return
        dedup_staging.clear_staging()
        self._refresh_staging()
        self.notify(get_global_i18n().t("duplicate_books.staging_cleared"), timeout=3)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "dedup-silent-btn":
            self.action_silent_dedup()
        elif event.button.id == "dedup-normal-btn":
            self.action_normal_dedup()
        elif event.button.id == "dedup-resume-btn":
            self.action_resume_dedup()
        elif event.button.id == "dedup-clear-btn":
            self.action_clear_staging()
        elif event.button.id == "dedup-cancel-btn":
            self.action_cancel()
