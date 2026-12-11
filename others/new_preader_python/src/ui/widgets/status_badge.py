"""统一状态徽标（N2 / P2.21）。

把 ``TaskStatus``、``OperationStatus`` 与爬取状态映射为同一套颜色/图标/文案，
避免每个页面各写一遍 ``remove_class/add_class`` 与三元文案。
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Dict, Optional, Tuple

from textual.widgets import Static

# status -> (可读文案, 图标, CSS class)
STATUS_STYLE_MAP: Dict[str, Tuple[str, str, str]] = {
    "pending": ("等待中", "○", "status-info"),
    "running": ("进行中", "◉", "status-info"),
    "paused": ("已暂停", "⏸", "status-warning"),
    "succeeded": ("已完成", "●", "status-success"),
    "failed": ("失败", "✖", "status-error"),
    "cancelled": ("已取消", "⊘", "status-warning"),
    "undone": ("已撤销", "↺", "status-warning"),
    "success": ("成功", "●", "status-success"),
    "error": ("错误", "✖", "status-error"),
    "warning": ("注意", "!", "status-warning"),
    "stopped": ("已停止", "⊘", "status-warning"),
}

_DEFAULT_STYLE = ("未知", "?", "status-info")


def status_style(status: Any) -> Tuple[str, str, str]:
    """把枚举/字符串归一为 (文案, 图标, CSS class)（纯函数）。"""
    key = status.value if isinstance(status, Enum) else str(status)
    return STATUS_STYLE_MAP.get(key, _DEFAULT_STYLE)


class StatusBadge(Static):
    """可更新的状态徽标；``text`` 可覆盖默认文案。"""

    DEFAULT_CSS = """
    StatusBadge { height: 1; padding: 0 1; }
    StatusBadge.status-info { color: $text; }
    StatusBadge.status-success { color: $success; }
    StatusBadge.status-warning { color: $warning; }
    StatusBadge.status-error { color: $error; }
    """

    def __init__(self, status: Any = "pending", text: Optional[str] = None, **kwargs: Any):
        self._status = status.value if isinstance(status, Enum) else str(status)
        self._text_override = text
        label, icon, _ = status_style(self._status)
        super().__init__(f"{icon} {text or label}", **kwargs)

    def on_mount(self) -> None:
        self._apply_classes()

    def _apply_classes(self) -> None:
        for css_class in ("status-info", "status-success", "status-warning", "status-error"):
            self.remove_class(css_class)
        self.add_class(status_style(self._status)[2])

    def set_status(self, status: Any, text: Optional[str] = None) -> None:
        self._status = status.value if isinstance(status, Enum) else str(status)
        if text is not None:
            self._text_override = text
        label, icon, _ = status_style(self._status)
        self.update(f"{icon} {self._text_override or label}")
        self._apply_classes()

    @property
    def status(self) -> str:
        return self._status
