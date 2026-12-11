"""通用执行前预览（N2 / P2.25）。

只做「操作预览」：``ConfirmDialog`` 仍负责纯确认，``BookViewDialog`` 仍负责
书籍内容预览，本弹窗不重复它们。同一组件可被批删/合并/转换/重排复用。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Sequence

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Label, Static


@dataclass(frozen=True)
class PreviewItem:
    action: str
    target: str
    before: str = ""
    after: str = ""
    risk: str = "low"


RISK_LABELS = {"low": "低", "medium": "中", "high": "高"}


def summarize_items(items: Sequence[PreviewItem]) -> str:
    """汇总操作数量与最高风险（纯函数，供确认文案复用）。"""
    if not items:
        return "没有需要执行的操作"
    high = sum(1 for item in items if item.risk == "high")
    return f"共 {len(items)} 项，高风险 {high} 项"


class OperationPreviewDialog(ModalScreen[bool]):
    """展示受影响对象清单，返回是否确认执行。"""

    DEFAULT_CSS = """
    OperationPreviewDialog { align: center middle; }
    OperationPreviewDialog > Vertical {
        width: 80%; height: 70%; border: round $accent; background: $surface;
    }
    OperationPreviewDialog DataTable { height: 1fr; }
    """

    BINDINGS = [
        ("escape", "cancel", "取消"),
        ("enter", "confirm", "确认执行"),
    ]

    def __init__(
        self,
        title: str,
        items: Sequence[PreviewItem],
        confirm_text: Optional[str] = None,
        *,
        columns: Optional[Sequence[str]] = None,
        read_only: bool = False,
    ):
        super().__init__()
        self.title = title
        self.items = tuple(items)
        self.confirm_text = confirm_text or "确认执行"
        # P3.18：列名与只读模式可配置，默认保持批删/转换等既有调用方行为不变
        self.columns = tuple(columns or ("操作", "目标", "之前", "之后", "风险"))
        self.read_only = read_only

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label(self.title, id="preview-title")
            yield Static(summarize_items(self.items), id="preview-summary")
            yield DataTable(id="preview-table", zebra_stripes=True)
            with Horizontal(id="preview-buttons"):
                yield Button("关闭" if self.read_only else self.confirm_text,
                             id="preview-confirm", variant="primary")
                yield Button("取消", id="preview-cancel")

    def on_mount(self) -> None:
        table = self.query_one("#preview-table", DataTable)
        table.add_columns(*self.columns)
        for item in self.items:
            fields = (
                item.action,
                item.target,
                item.before,
                item.after,
                RISK_LABELS.get(item.risk, item.risk),
            )
            table.add_row(*fields[:len(self.columns)])
        # 与既有 ConfirmDialog 一致：默认焦点放在确认按钮，
        # 否则焦点落在 DataTable 上会吞掉 enter 绑定，导致确认键失效。
        self.set_focus(self.query_one("#preview-confirm", Button))

    def action_confirm(self) -> None:
        self.dismiss(False if self.read_only else True)

    def action_cancel(self) -> None:
        self.dismiss(False)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(False if self.read_only else event.button.id == "preview-confirm")
