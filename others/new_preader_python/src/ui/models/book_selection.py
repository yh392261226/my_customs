"""跨页选择模型（N2 / P2.24）。

把 ``batch_ops_dialog.py``、``duplicate_books_dialog.py``、
``crawler_management_screen.py`` 各自维护的 ``selected_* = set()``
收敛为一个与分页无关的领域对象：翻页只改变「当前可见键」，不改变选中集合。
"""

from __future__ import annotations

from typing import Iterable, Iterator, Set, Tuple


class BookSelectionModel:
    """书籍跨页选择状态；键通常是书籍绝对路径。

    Args:
        keys: 初始选中键。
    """

    def __init__(self, keys: Iterable[str] = ()):
        self._selected: Set[str] = set(keys)
        self._excluded: Set[str] = set()

    def select(self, key: str) -> None:
        self._selected.add(key)
        self._excluded.discard(key)

    def deselect(self, key: str) -> None:
        self._selected.discard(key)

    def toggle(self, key: str) -> bool:
        """切换单项选中状态，返回切换后是否选中。"""
        if key in self._selected:
            self.deselect(key)
            return False
        self.select(key)
        return True

    def is_selected(self, key: str) -> bool:
        return key in self._selected and key not in self._excluded

    def select_page(self, page_keys: Iterable[str]) -> None:
        for key in page_keys:
            self.select(key)

    def clear_page(self, page_keys: Iterable[str]) -> None:
        for key in page_keys:
            self.deselect(key)

    def toggle_page(self, page_keys: Iterable[str]) -> bool:
        """整页全选/取消：该页已全选则清空此页，否则补齐此页。

        Returns:
            操作后该页是否处于全选状态。
        """
        keys = list(page_keys)
        if keys and all(self.is_selected(key) for key in keys):
            self.clear_page(keys)
            return False
        self.select_page(keys)
        return True

    def select_all(self, all_keys: Iterable[str]) -> None:
        self._excluded.clear()
        self.select_page(all_keys)

    def exclude(self, key: str) -> None:
        """「全选但排除某几项」场景：不影响后续重新 select。"""
        self._excluded.add(key)

    def is_excluded(self, key: str) -> bool:
        return key in self._excluded

    def clear(self) -> None:
        self._selected.clear()
        self._excluded.clear()

    def copy(self) -> "BookSelectionModel":
        """返回独立副本；供刷新/排序前后保存并恢复选中状态。"""
        clone = BookSelectionModel(self._selected)
        clone._excluded = set(self._excluded)
        return clone

    def selected_paths(self) -> Tuple[str, ...]:
        """返回稳定的选中路径快照（按字典序，便于缓存 key 与预览）。"""
        return tuple(sorted(key for key in self._selected if key not in self._excluded))

    def __iter__(self) -> Iterator[str]:
        """按稳定顺序迭代选中键，兼容既有的集合式遍历。"""
        return iter(self.selected_paths())

    @property
    def count(self) -> int:
        return len(self.selected_paths())

    def __len__(self) -> int:
        return self.count

    def __contains__(self, key: str) -> bool:
        return self.is_selected(key)
