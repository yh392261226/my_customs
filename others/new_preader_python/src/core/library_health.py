"""书库健康统计（N5 / P5.15）。

把七类健康问题的判定收敛为可注入依赖的纯函数，UI 只负责展示与跳转；
``collect_library_health`` 返回的报告同时提供「数量」与「对应书籍路径」，
使「点击条目跳到书架筛选结果」不需要在界面层再算一遍。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Sequence, Tuple

from src.utils.book_title_utils import normalize_book_title

# 七类健康问题，顺序即面板展示顺序
HEALTH_CATEGORY_KEYS: Tuple[str, ...] = (
    "missing_file",        # 缺失文件
    "oversized",           # 超大文件
    "encoding_error",      # 编码异常
    "no_metadata",         # 无元数据
    "suspected_duplicate", # 疑似重复
    "unclassified",        # 未归类
    "recycle_bin_usage",   # 回收站占用
)
DEFAULT_LARGE_FILE_BYTES = 50 * 1024 * 1024


@dataclass(frozen=True)
class HealthFinding:
    """一类健康问题的统计结果；``paths`` 供书架页按集合筛选。"""

    key: str
    count: int = 0
    paths: Tuple[str, ...] = ()
    total_bytes: int = 0
    detail: str = ""

    @property
    def jumpable(self) -> bool:
        """回收站占用不是书籍集合，不能跳到书架筛选。"""
        return bool(self.paths)


@dataclass(frozen=True)
class LibraryHealthReport:
    findings: Tuple[HealthFinding, ...]
    total_books: int = 0
    total_bytes: int = 0

    def by_key(self, key: str) -> HealthFinding:
        for finding in self.findings:
            if finding.key == key:
                return finding
        return HealthFinding(key)

    def paths_for(self, key: str) -> Tuple[str, ...]:
        return self.by_key(key).paths


def detect_encoding_issue(path: str, limit: int = 65536) -> bool:
    """读取文件头部，utf-8 / gb18030 都解不开时视为编码异常。

    只做有限字节的只读探测；文件不存在由 ``missing_file`` 类别负责，这里返回 False。
    """
    try:
        with open(path, "rb") as handle:
            data = handle.read(limit)
    except OSError:
        return False
    if not data:
        return False
    for encoding in ("utf-8", "gb18030"):
        try:
            data.decode(encoding)
            return False
        except UnicodeDecodeError:
            continue
    return True


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def collect_library_health(
    books: Sequence[Any],
    *,
    large_file_bytes: int = DEFAULT_LARGE_FILE_BYTES,
    recycle_bin_stats: Optional[Mapping[str, Any]] = None,
    encoding_checker: Optional[Callable[[str], bool]] = None,
    file_exists: Optional[Callable[[str], bool]] = None,
) -> LibraryHealthReport:
    """统计七类健康问题（纯函数，IO 通过可注入回调隔离）。

    Args:
        books: 书籍对象序列（``Book`` 或带同名属性的对象）。
        large_file_bytes: 「超大文件」阈值，默认 50 MB。
        recycle_bin_stats: ``{"count": int, "bytes": int}``，由 UI 从 ``RecycleBin`` 取。
        encoding_checker: 编码异常探测回调，默认 ``detect_encoding_issue``。
        file_exists: 文件存在性回调，默认 ``os.path.exists``。
    """
    exists = file_exists or os.path.exists
    check_encoding = encoding_checker or detect_encoding_issue
    book_list = list(books)
    buckets: Dict[str, list] = {key: [] for key in HEALTH_CATEGORY_KEYS}
    byte_counts: Dict[str, int] = {key: 0 for key in HEALTH_CATEGORY_KEYS}
    total_bytes = 0
    by_title: Dict[str, list] = {}

    for book in book_list:
        path = _text(getattr(book, "path", ""))
        size = getattr(book, "file_size", None) or getattr(book, "size", None) or 0
        try:
            size = int(size)
        except (TypeError, ValueError):
            size = 0
        total_bytes += size

        missing = bool(getattr(book, "file_not_found", False)) or (bool(path) and not exists(path))
        if missing:
            buckets["missing_file"].append(path)
        if size > large_file_bytes:
            buckets["oversized"].append(path)
            byte_counts["oversized"] += size
        if not missing and path and check_encoding(path):
            buckets["encoding_error"].append(path)

        author = _text(getattr(book, "author", "")).strip()
        tags = _text(getattr(book, "tags", "")).strip()
        categories = getattr(book, "categories", None) or []
        if not tags and not categories and author in ("", "未知作者"):
            buckets["no_metadata"].append(path)
        if not categories:
            buckets["unclassified"].append(path)
        core = normalize_book_title(_text(getattr(book, "title", "")))
        by_title.setdefault(core, []).append(path)

    for paths in by_title.values():
        if len(paths) > 1:
            buckets["suspected_duplicate"].extend(paths)

    stats = dict(recycle_bin_stats or {})
    recycle_count = int(stats.get("count") or 0)
    recycle_bytes = int(stats.get("bytes") or 0)
    byte_counts["recycle_bin_usage"] = recycle_bytes

    findings = tuple(
        HealthFinding(
            key=key,
            count=recycle_count if key == "recycle_bin_usage" else len(buckets[key]),
            paths=tuple(sorted(set(buckets[key]))),
            total_bytes=byte_counts[key],
        )
        for key in HEALTH_CATEGORY_KEYS
    )
    return LibraryHealthReport(
        findings=findings, total_books=len(book_list), total_bytes=total_bytes
    )


def recycle_bin_usage(recycle_bin: Any) -> Dict[str, int]:
    """从 ``RecycleBin`` 汇总占用；兼容不同版本的条目字段名（供 UI 调用）。"""
    try:
        count = int(recycle_bin.count())
        items: Iterable[Mapping[str, Any]] = recycle_bin.list_items()
    except Exception:
        return {"count": 0, "bytes": 0}
    total = 0
    for item in items:
        try:
            total += int(item.get("file_size") or item.get("size") or 0)
        except (TypeError, ValueError, AttributeError):
            continue
    return {"count": count, "bytes": total}
