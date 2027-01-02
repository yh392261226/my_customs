"""
数据访问层：直接读取 newreader 的 SQLite 数据库（与 DatabaseManager 共用同一文件）。

为保证对表结构变动的兼容性，列表/详情统一使用 SELECT *，
由调用方按需取用字段。
"""

import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from src.core.database_manager import DatabaseManager
from src.utils.string_utils import match_like_pattern, register_sqlite_text_norm

_dm_instance = None


def _get_dm() -> "DatabaseManager":
    global _dm_instance
    if _dm_instance is None:
        _dm_instance = DatabaseManager()
    return _dm_instance


def get_db_path() -> str:
    return _get_dm().get_db_path()


def _register_reading_progress(conn: sqlite3.Connection) -> None:
    """注册 READING_PROGRESS(path) SQL 函数，供全库按阅读进度排序。

    与 :func:`src.api.routes._with_progress_summary` 共用同一份跨设备最新进度摘要，
    只在连接内首次调用时读取 book_metadata，避免 ORDER BY 每行重复扫表。
    """
    cache: Dict[str, Dict[str, Dict[str, Any]]] = {}

    def progress(path: Any) -> float:
        if "summaries" not in cache:
            try:
                from src.core.reading_progress_service import reading_progress_summaries
                cache["summaries"] = reading_progress_summaries(list_progress_metadata())
            except Exception:  # noqa: BLE001
                cache["summaries"] = {}
        summary = cache["summaries"].get(str(path or "")) or {}
        try:
            return float(summary.get("progress", 0.0) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    conn.create_function("READING_PROGRESS", 1, progress, deterministic=True)


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(get_db_path(), timeout=15)
    conn.row_factory = sqlite3.Row
    register_sqlite_text_norm(conn)
    _register_reading_progress(conn)
    conn.execute("PRAGMA busy_timeout=15000")
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:
        pass
    return conn


def rows_to_dicts(rows) -> List[Dict[str, Any]]:
    return [dict(r) for r in rows]


# 集合 -> 表/主键/可搜索列 的映射
COLLECTIONS: Dict[str, Dict[str, Any]] = {
    "books": {
        "table": "books",
        "pk": "path",
        "pk_type": "text",
        "search": ["title", "author", "pinyin", "tags", "categories", "format", "metadata", "path"],
        "order_by": "add_date DESC",
    },
    "websites": {
        "table": "novel_sites",
        "pk": "id",
        "pk_type": "int",
        "search": ["name", "url", "tags", "parser", "status", "pinyin"],
        "order_by": "id DESC",
    },
    "crawls": {
        "table": "crawl_history",
        "pk": "id",
        "pk_type": "int",
        "search": ["novel_title", "novel_id", "status", "book_type", "error_message", "pinyin"],
        "order_by": "id DESC",
    },
}


def collection_exists(name: str) -> bool:
    return name in COLLECTIONS


_COLUMN_CACHE: Dict[str, List[str]] = {}


def get_columns(table: str) -> List[str]:
    """返回表真实存在的列名（带缓存），用于过滤不存在的搜索/写入列。"""
    if table in _COLUMN_CACHE:
        return _COLUMN_CACHE[table]
    conn = get_conn()
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        cols = [r["name"] for r in rows]
    finally:
        conn.close()
    _COLUMN_CACHE[table] = cols
    return cols


# 离线书单索引只取轻量字段，避免把 metadata（章节正文）整表读进内存与 JSON
BOOK_INDEX_COLUMNS = ("path", "title", "author", "format", "pinyin", "tags", "categories", "status", "file_size", "add_date")


def list_book_index() -> List[Dict[str, Any]]:
    """返回全量书籍的精简索引（不分页），供浏览器端离线书库与离线搜索使用。"""
    cols = [c for c in BOOK_INDEX_COLUMNS if c in set(get_columns("books"))]
    if not cols:
        return []
    sql = "SELECT %s FROM books ORDER BY add_date DESC" % ", ".join(cols)
    conn = get_conn()
    try:
        return rows_to_dicts(conn.execute(sql).fetchall())
    finally:
        conn.close()


def list_progress_metadata() -> List[Dict[str, Any]]:
    """一次读出 book_metadata 的进度相关行，供书库卡片聚合跨设备进度（P6.16）。"""
    conn = get_conn()
    try:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(book_metadata)").fetchall()}
        if "book_path" not in cols:
            return []
        fields = [c for c in ("book_path", "user_id", "metadata", "last_updated") if c in cols]
        return rows_to_dicts(conn.execute("SELECT %s FROM book_metadata" % ", ".join(fields)).fetchall())
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def query_paginated(collection: str, q: str, page: int, page_size: int, offset: int,
                    extra_where: Optional[str] = None,
                    extra_params: Optional[list] = None,
                    order_by: Optional[str] = None) -> Tuple[List[Dict[str, Any]], int]:
    spec = COLLECTIONS[collection]
    table = spec["table"]
    search_cols = spec["search"]
    effective_order_by = order_by or spec["order_by"]

    params: List[Any] = []
    where_clauses: List[str] = []
    actual_cols = set(get_columns(table))
    search_cols = [c for c in search_cols if c in actual_cols]
    if q:
        pattern = match_like_pattern(q)
        search_clauses = []
        for col in search_cols:
            search_clauses.append(f"MATCH_NORM({col}) LIKE ? ESCAPE '\\'")
            params.append(pattern)
        if search_clauses:
            # 关键词在列之间取 OR；与额外筛选条件之间取 AND
            where_clauses.append("(" + " OR ".join(search_clauses) + ")")
    if extra_where:
        where_clauses.append("(" + extra_where + ")")
        if extra_params:
            params.extend(extra_params)

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    conn = get_conn()
    try:
        total = conn.execute(f"SELECT COUNT(*) FROM {table} {where_sql}", params).fetchone()[0]
        rows = conn.execute(
            f"SELECT * FROM {table} {where_sql} ORDER BY {effective_order_by} LIMIT ? OFFSET ?",
            params + [page_size, offset],
        ).fetchall()
        return rows_to_dicts(rows), total
    finally:
        conn.close()


def distinct(collection: str, field: str, limit: int = 300) -> List[Any]:
    """返回某列的去重非空值（字段需为白名单内，已在调用方校验）。"""
    spec = COLLECTIONS[collection]
    table = spec["table"]
    actual_cols = set(get_columns(table))
    if field not in actual_cols:
        return []
    conn = get_conn()
    try:
        rows = conn.execute(
            f"SELECT DISTINCT {field} FROM {table} WHERE {field} IS NOT NULL AND {field} != '' ORDER BY {field} LIMIT ?",
            (limit,),
        ).fetchall()
        return [r[0] for r in rows if r[0] is not None]
    finally:
        conn.close()


def get_one(collection: str, pk_value: Any) -> Optional[Dict[str, Any]]:
    spec = COLLECTIONS[collection]
    table = spec["table"]
    pk = spec["pk"]
    conn = get_conn()
    try:
        row = conn.execute(f"SELECT * FROM {table} WHERE {pk} = ?", (pk_value,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def count_all(collection: str) -> int:
    spec = COLLECTIONS[collection]
    conn = get_conn()
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {spec['table']}").fetchone()[0]
    finally:
        conn.close()


def insert_row(collection: str, data: Dict[str, Any]) -> Any:
    """插入一行，返回生成的主键（自增 id 由数据库生成）。"""
    spec = COLLECTIONS[collection]
    table = spec["table"]
    pk = spec["pk"]

    actual_cols = set(get_columns(table))
    cols = [k for k in data.keys() if k in actual_cols]
    if not cols:
        raise ValueError("无可写入字段")
    placeholders = ", ".join("?" for _ in cols)
    col_sql = ", ".join(cols)
    values = [data[c] for c in cols]

    conn = get_conn()
    try:
        cur = conn.execute(f"INSERT INTO {table} ({col_sql}) VALUES ({placeholders})", values)
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def update_row(collection: str, pk_value: Any, data: Dict[str, Any]) -> bool:
    spec = COLLECTIONS[collection]
    table = spec["table"]
    pk = spec["pk"]

    actual_cols = set(get_columns(table))
    cols = [k for k in data.keys() if k in actual_cols and k != pk and data.get(k) is not None]
    if not cols:
        return True
    set_sql = ", ".join(f"{c} = ?" for c in cols)
    values = [data[c] for c in cols] + [pk_value]

    conn = get_conn()
    try:
        cur = conn.execute(f"UPDATE {table} SET {set_sql} WHERE {pk} = ?", values)
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def delete_row(collection: str, pk_value: Any) -> bool:
    spec = COLLECTIONS[collection]
    table = spec["table"]
    pk = spec["pk"]
    conn = get_conn()
    try:
        cur = conn.execute(f"DELETE FROM {table} WHERE {pk} = ?", (pk_value,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def exists_row(collection: str, pk_value: Any) -> bool:
    return get_one(collection, pk_value) is not None
