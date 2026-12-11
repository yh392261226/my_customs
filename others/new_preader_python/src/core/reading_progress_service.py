"""阅读进度维护服务。

把「清除阅读历史」「重置统计进度」两类共享逻辑集中到一个服务里，
供 ``Bookshelf`` 与 ``StatisticsDirect`` 复用，避免各自直接拼 SQL。
"""

import json
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, FrozenSet, Iterable, Iterator, Optional, Tuple

from src.core.database_manager import DatabaseManager
from src.utils.logger import get_logger
from src.utils.sql_builders import ReadingHistoryFilter

logger = get_logger(__name__)


# P6.16：本次进度请求所属设备名，由 HTTP 入口按 User-Agent 设置，
# 落库回调在同一线程同步读取，避免改动既有进度回调签名。
_DEVICE_NAME_VAR: ContextVar[str] = ContextVar("newreader_progress_device_name", default="")


def device_name_from_user_agent(user_agent: str) -> str:
    """把 User-Agent 归一化为「平台 + 浏览器」的短设备名（纯函数）。"""
    ua = str(user_agent or "").lower()
    if "iphone" in ua:
        platform = "iPhone"
    elif "ipad" in ua or "ipod" in ua:
        platform = "iPad"
    elif "android" in ua:
        platform = "Android 平板" if "mobile" not in ua else "Android 手机"
    elif "windows" in ua:
        platform = "Windows"
    elif "mac os" in ua or "macintosh" in ua:
        platform = "Mac"
    elif "linux" in ua:
        platform = "Linux"
    else:
        platform = "未知设备"
    if "edg/" in ua or "edge/" in ua:
        browser = "Edge"
    elif "opr/" in ua or "opera" in ua:
        browser = "Opera"
    elif "firefox" in ua or "fxios" in ua:
        browser = "Firefox"
    elif "crios" in ua or "chrome" in ua or "chromium" in ua:
        browser = "Chrome"
    elif "safari" in ua:
        browser = "Safari"
    else:
        browser = "浏览器"
    return f"{platform} {browser}"


@contextmanager
def progress_device_scope(user_agent: str) -> Iterator[str]:
    """在进度写入链路内绑定设备名；退出后必须恢复，避免线程复用串设备。"""
    token = _DEVICE_NAME_VAR.set(device_name_from_user_agent(user_agent))
    try:
        yield _DEVICE_NAME_VAR.get()
    finally:
        _DEVICE_NAME_VAR.reset(token)


def current_device_name() -> str:
    return _DEVICE_NAME_VAR.get()


def reading_progress_summaries(rows: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """把 book_metadata 行归一化为 book_path -> 最新进度摘要（纯函数）。

    供书库卡片展示跨设备进度；同一路径多用户时取 ``updated_at`` 最新的一条，
    无进度 / JSON 损坏 / 缺路径的行直接跳过。
    """
    summaries: Dict[str, Dict[str, Any]] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        path = str(row.get("book_path") or "")
        if not path:
            continue
        raw = row.get("metadata")
        if isinstance(raw, str):
            try:
                meta = json.loads(raw)
            except (ValueError, TypeError):
                continue
        elif isinstance(raw, dict):
            meta = raw
        else:
            continue
        if not isinstance(meta, dict):
            continue
        try:
            progress = float(meta.get("reading_progress") or 0)
        except (TypeError, ValueError):
            continue
        if progress <= 0:
            continue
        updated_at = str(meta.get("updated_at") or meta.get("last_updated")
                         or row.get("last_updated") or "")
        previous = summaries.get(path)
        if previous and previous["updated_at"] > updated_at:
            continue
        summaries[path] = {
            "progress": progress,
            "device_name": str(meta.get("device_name") or ""),
            "updated_at": updated_at,
        }
    return summaries


@dataclass(frozen=True)
class ReadingProgressResetResult:
    deleted_history: int
    updated_metadata: int
    affected_paths: Tuple[str, ...]


class ReadingProgressService:
    """统一维护阅读历史与阅读进度元数据。"""

    PROGRESS_METADATA_KEYS: FrozenSet[str] = frozenset(
        {
            "last_read_date",
            "reading_progress",
            "total_pages",
            "word_count",
            "current_page",
            "current_position",
            "anchor_text",
            "anchor_hash",
        }
    )

    def __init__(self, db_manager: DatabaseManager):
        self.db_manager = db_manager

    def clear_history(
        self,
        book_path: Optional[str] = None,
        user_id: Optional[int] = None,
        *,
        clear_metadata_progress: bool = True,
    ) -> int:
        """删除阅读历史，并同步清除对应书籍的进度元数据。

        Returns:
            被删除的 ``reading_history`` 行数。
        """
        affected_paths = (
            self._collect_affected_paths(book_path, user_id)
            if clear_metadata_progress
            else ()
        )
        deleted = self.db_manager.delete_reading_history(book_path, user_id)
        if clear_metadata_progress:
            self._clear_metadata_progress(affected_paths, user_id)
        return deleted

    def reset_statistics(
        self, user_id: Optional[int] = None
    ) -> ReadingProgressResetResult:
        """重置统计数据：先收集受影响路径，再删除历史，最后清理进度字段。"""
        affected_paths = self._collect_affected_paths(None, user_id)
        deleted = self.clear_history(
            None, user_id, clear_metadata_progress=False
        )
        updated = self._clear_metadata_progress(affected_paths, user_id)
        return ReadingProgressResetResult(
            deleted_history=deleted,
            updated_metadata=updated,
            affected_paths=tuple(affected_paths),
        )

    def _collect_affected_paths(
        self, book_path: Optional[str], user_id: Optional[int]
    ) -> Tuple[str, ...]:
        history_filter = ReadingHistoryFilter(
            book_path=book_path,
            user_id=user_id,
        )
        where_clause = history_filter.where_clause()
        query = f"""
            SELECT DISTINCT book_path FROM reading_history{where_clause}
            UNION
            SELECT DISTINCT book_path FROM book_metadata{where_clause}
        """
        try:
            with sqlite3.connect(self.db_manager.db_path) as conn:
                rows = conn.execute(
                    query, history_filter.params + history_filter.params
                ).fetchall()
                return tuple(str(row[0]) for row in rows if row[0])
        except sqlite3.Error as exc:
            logger.error(f"收集阅读进度相关路径失败: {exc}")
            return ()

    def _clear_metadata_progress(
        self, paths: Iterable[str], user_id: Optional[int]
    ) -> int:
        path_list = tuple(dict.fromkeys(str(path) for path in paths if path))
        if not path_list:
            return 0

        placeholders = ", ".join("?" for _ in path_list)
        query = (
            "SELECT book_path, user_id, metadata FROM book_metadata "
            f"WHERE book_path IN ({placeholders})"
        )
        params: list[Any] = list(path_list)
        if user_id is not None:
            query += " AND user_id = ?"
            params.append(user_id)

        updated = 0
        now = datetime.now().isoformat()
        try:
            with sqlite3.connect(self.db_manager.db_path) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(query, params).fetchall()
                for row in rows:
                    metadata = self._strip_progress_metadata(row["metadata"])
                    original = self._parse_metadata(row["metadata"])
                    if metadata == original:
                        continue
                    if metadata:
                        conn.execute(
                            """
                            UPDATE book_metadata
                            SET metadata = ?, last_updated = ?
                            WHERE book_path = ? AND user_id = ?
                            """,
                            (
                                json.dumps(metadata, ensure_ascii=False),
                                now,
                                row["book_path"],
                                row["user_id"],
                            ),
                        )
                    else:
                        conn.execute(
                            "DELETE FROM book_metadata WHERE book_path = ? AND user_id = ?",
                            (row["book_path"], row["user_id"]),
                        )
                    updated += 1
                conn.commit()
        except sqlite3.Error as exc:
            logger.error(f"清除书籍进度元数据失败: {exc}")
        return updated

    @classmethod
    def _parse_metadata(cls, raw: Any) -> Dict[str, Any]:
        try:
            parsed = json.loads(raw or "{}")
            return parsed if isinstance(parsed, dict) else {}
        except (json.JSONDecodeError, TypeError):
            return {}

    @classmethod
    def _strip_progress_metadata(cls, raw: Any) -> Dict[str, Any]:
        metadata = cls._parse_metadata(raw)
        return {
            key: value
            for key, value in metadata.items()
            if key not in cls.PROGRESS_METADATA_KEYS
        }
