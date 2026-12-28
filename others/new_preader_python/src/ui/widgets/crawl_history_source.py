"""爬取历史的服务端分页数据源与视图转换（N3 / P3.4、P3.5）。

把 ``DatabaseManager`` 的 count / paged 查询包装成 ``PagedDataSource``，
供 ``AsyncPagedTableController`` 复用；筛选条件、缓存 key 与 DB 行→视图
转换都集中在这里，屏幕只负责渲染与派发，不手写 SQL、缓存字符串或逐条
``FileUtils.get_file_size()``。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Iterable, List, Mapping, Optional

from src.ui.widgets.async_paged_table import PageResult
from src.utils.cache_utils import TTLLRUCache, make_cache_key
from src.utils.sql_builders import (
    CrawlHistoryQuery,
    normalize_history_keyword,
    normalize_history_keyword_literal,
)


class CrawlHistoryDataSource:
    """``PagedDataSource`` 实现：页缓存 key 由公共 ``make_cache_key`` 生成。"""

    def __init__(
        self,
        db_manager: Any,
        site_id: int = 0,
        *,
        cache: Optional[TTLLRUCache] = None,
    ):
        self.db_manager = db_manager
        self.site_id = int(site_id or 0)
        self.cache = (
            cache if cache is not None else TTLLRUCache(max_size=32, ttl_seconds=60.0)
        )

    def invalidate(self) -> None:
        """写操作（爬取完成/重试/删除）后清空该站点的页缓存。"""
        self.cache.clear()

    def fetch(
        self,
        offset: int,
        limit: int,
        filters: Dict[str, str],
        sort: str,
    ) -> PageResult:
        query = CrawlHistoryQuery(self.site_id, dict(filters), sort)
        key = make_cache_key(*query.cache_parts(limit, offset))
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        total = self.db_manager.get_crawl_history_count(
            self.site_id, dict(filters), sort
        )
        rows = self.db_manager.get_crawl_history_paged(
            self.site_id, offset, limit, dict(filters), sort
        )
        result = PageResult(
            items=tuple(rows), total=int(total), offset=offset, limit=limit
        )
        self.cache.set(key, result)
        return result


def build_history_filters(
    filter_bar: Mapping[str, str], keyword: str = ""
) -> Dict[str, str]:
    """合并 ``FilterBar.get_filters()`` 与既有搜索关键词（纯函数）。

    关键词与「正常搜索」同口径归一化：先剥书名号/章节号/作者与站点后缀，
    再统一简繁、全半角并去标点空白；其余筛选字段保持原值。这样
    ``on_filters_changed()`` 的条件去重与分页缓存也按归一词生效。
    """
    merged: Dict[str, str] = {
        str(key): str(value or "").strip() for key, value in filter_bar.items()
    }
    raw_keyword = merged.get("keyword") or str(keyword or "").strip()
    merged["keyword"] = normalize_history_keyword(raw_keyword)
    literal = normalize_history_keyword_literal(raw_keyword)
    if literal and literal != merged["keyword"]:
        merged["keyword_literal"] = literal
    return {key: value for key, value in merged.items() if value}


def history_row_to_view(
    row: Mapping[str, Any],
    categories_map: Mapping[str, str],
    success_text: str,
    failed_text: str,
) -> Dict[str, Any]:
    """DB 行 → 屏幕显示字典（纯函数）；文件大小直接读 P3.3 落库字段。"""
    raw_status = str(row.get("status") or "")
    raw_time = str(row.get("crawl_time") or "")
    try:
        crawl_time = datetime.fromisoformat(raw_time).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        crawl_time = raw_time
    file_path = str(row.get("file_path") or "")
    return {
        "id": row.get("id"),
        "novel_id": row.get("novel_id", ""),
        "novel_title": row.get("novel_title", ""),
        "categories": categories_map.get(file_path, ""),
        "crawl_time": crawl_time,
        "status": success_text if raw_status == "success" else failed_text,
        "status_raw": raw_status,
        "file_path": file_path,
        "file_size": int(row.get("file_size") or 0),
        "error_message": row.get("error_message", "") or "",
        "book_type": row.get("book_type", "短篇"),
        "chapter_count": row.get("chapter_count", 0),
        "last_chapter_index": row.get("last_chapter_index", -1),
        "last_chapter_title": row.get("last_chapter_title", ""),
        "serial_mode": row.get("serial_mode", 0),
        "content_hash": row.get("content_hash", ""),
        "first_crawl_time": row.get("first_crawl_time") or crawl_time,
        "last_update_time": row.get("last_update_time", "") or "",
        "pinyin": row.get("pinyin", "") or "",
    }


_SUCCESS_TEXTS = frozenset({"success", "成功", "succeeded", "ok", "done"})


def collect_retry_targets(
    items: Iterable[Mapping[str, Any]],
    *,
    failed_status: str = "failed",
    failed_text: str = "",
) -> List[str]:
    """从选中的历史记录中筛出失败项，返回去重后的书籍 ID（纯函数）。

    优先用 ``status_raw``（DB 原始值）；旧快照没有该字段时才退回本地化
    ``status`` 文案。排除合并产生的 ``merged_`` 伪 ID 与空值，保持首次出现顺序。
    """
    seen = set()
    targets: List[str] = []
    for item in items:
        raw = str(item.get("status_raw") or "").strip().lower()
        if raw:
            is_failed = raw == failed_status
        else:
            text = str(item.get("status") or "").strip()
            is_failed = (
                text == failed_text
                if failed_text
                else bool(text) and text.strip().lower() not in _SUCCESS_TEXTS
            )
        if not is_failed:
            continue
        novel_id = str(item.get("novel_id") or "").strip()
        if not novel_id or novel_id.startswith("merged_") or novel_id in seen:
            continue
        seen.add(novel_id)
        targets.append(novel_id)
    return targets
