"""浏览器阅读器的书籍公开标识。

数据库以 ``path`` 作为主键，但局域网书库页面不能把物理路径暴露到 URL 里。
这里用规范化后的书籍路径生成稳定、不可逆的短 key，供 ``/reader?book=``、
``/download_book?book=`` 与离线书库缓存使用。路径不变时 key 不变，
程序重启、换端口或换设备访问都不会影响它。
"""

import hashlib
import os
import re
import threading
import time
from pathlib import Path
from typing import Optional

_BOOK_KEY_RE = re.compile(r"^[0-9a-f]{20}$")

# 打开书籍一次请求会多次查询路径白名单；全量书库加载一次要数秒，
# 因此在进程内缓存路径列表、规范化路径集合与 key→path 映射。
# SQLite 处于 WAL 模式，用主库/-wal/-shm 的 mtime+size 作为变更指纹，
# 另设 TTL 兜底，避免极端情况下指纹未变时长期读到旧数据。
_CACHE_TTL_SECONDS = 30.0
_cache_lock = threading.Lock()
_cache = {
    "fingerprint": None,
    "paths": [],
    "normalized": frozenset(),
    "key_to_path": {},
    "loaded_at": 0.0,
}


def _book_key_from_normalized(normalized: str) -> str:
    """从已规范化路径生成 key，避免对同一路径重复 realpath。"""
    try:
        data = str(normalized).encode("utf-8", "surrogatepass")
    except Exception:
        data = str(normalized).encode("utf-8", "replace")
    return hashlib.sha256(data).hexdigest()[:20]


def book_key_for_path(path: str) -> str:
    """根据书籍路径生成 20 位十六进制公开标识；路径为空时返回空串。"""
    if not path:
        return ""
    try:
        normalized = os.path.normcase(os.path.realpath(os.path.abspath(str(path))))
    except Exception:
        normalized = str(path)
    return _book_key_from_normalized(normalized)


def is_book_key(value: str) -> bool:
    """判断字符串是否像本模块生成的公开标识。"""
    return bool(_BOOK_KEY_RE.fullmatch((value or "").strip().lower()))


def book_id_for_path(path: str) -> str:
    """内部书籍 ID：沿用文件名（不含扩展名），保持进度/标注等历史数据兼容。"""
    if not path:
        return ""
    try:
        return Path(str(path)).stem
    except Exception:
        return str(path)


def book_path_from_dict_or_obj(item) -> str:
    """兼容 Book 对象与 dict 两种书库记录形式。"""
    if isinstance(item, dict):
        value = item.get("path")
    else:
        value = getattr(item, "path", "")
    return str(value or "")


def _book_db_fingerprint():
    """返回 SQLite 主库与 WAL/SHM 的轻量变更指纹；失败时用固定值。"""
    try:
        from src.api import db
        db_path = db.get_db_path()
    except Exception:
        return ("unavailable",)
    parts = []
    for candidate in (db_path, db_path + "-wal", db_path + "-shm"):
        try:
            stat = os.stat(candidate)
            parts.append((stat.st_mtime_ns, stat.st_size))
        except OSError:
            parts.append((0, 0))
    return tuple(parts)


def _load_known_book_paths():
    """直接从数据库读取路径，避免构造 Bookshelf 全量加载书与阅读历史。"""
    paths = []
    norms = []
    seen = set()

    def add(path):
        value = str(path or "").strip()
        if not value or value == "already_exists":
            return
        try:
            norm = os.path.normcase(os.path.realpath(os.path.abspath(value)))
        except Exception:
            norm = value
        if norm not in seen:
            seen.add(norm)
            paths.append(value)
            norms.append(norm)

    try:
        from src.api import db
        conn = db.get_conn()
        try:
            # 与 Bookshelf._load_books()/DatabaseManager 的加载顺序保持一致，
            # 避免依赖 known_book_paths() 顺序的旧调用点行为变化。
            try:
                book_rows = conn.execute(
                    "SELECT path FROM books WHERE path IS NOT NULL AND path != '' "
                    "ORDER BY pinyin ASC"
                ).fetchall()
            except Exception:
                book_rows = conn.execute(
                    "SELECT path FROM books WHERE path IS NOT NULL AND path != ''"
                ).fetchall()
            for row in book_rows:
                add(row[0])
            try:
                columns = {row[1] for row in conn.execute("PRAGMA table_info(crawl_history)")}
            except Exception:
                columns = set()
            if "file_path" in columns:
                for row in conn.execute(
                    "SELECT file_path FROM crawl_history "
                    "WHERE file_path IS NOT NULL AND file_path != ''"
                ):
                    add(row[0])
        finally:
            conn.close()
    except Exception:
        pass

    return paths, norms


def invalidate_known_book_paths_cache() -> None:
    """显式清空路径白名单缓存（书库/爬取记录被外部改动时可调用）。"""
    with _cache_lock:
        _cache["fingerprint"] = None
        _cache["paths"] = []
        _cache["normalized"] = frozenset()
        _cache["key_to_path"] = {}
        _cache["loaded_at"] = 0.0


def _refresh_cache_locked() -> None:
    """调用方须持有 _cache_lock。"""
    fingerprint = _book_db_fingerprint()
    now = time.monotonic()
    if (_cache["fingerprint"] == fingerprint
            and now - _cache["loaded_at"] < _CACHE_TTL_SECONDS):
        return

    paths, norms = _load_known_book_paths()
    # 建 key 映射时复用加载阶段已算出的规范化路径，避免再次 realpath 全库。
    key_to_path = {}
    for path, norm in zip(paths, norms):
        key = _book_key_from_normalized(norm)
        if key:
            key_to_path.setdefault(key, path)

    _cache["fingerprint"] = fingerprint
    _cache["paths"] = paths
    _cache["normalized"] = frozenset(norms)
    _cache["key_to_path"] = key_to_path
    _cache["loaded_at"] = now


def known_book_paths():
    """返回允许通过浏览器阅读器打开的路径：书库 + 爬取成功记录。"""
    with _cache_lock:
        _refresh_cache_locked()
        return list(_cache["paths"])


def is_known_book_path(path: str) -> bool:
    """路径白名单：书库或爬取记录中登记过的文件才允许浏览器打开。"""
    target = str(path or "").strip()
    if not target:
        return False
    try:
        target = os.path.normcase(os.path.realpath(os.path.abspath(target)))
    except Exception:
        pass
    with _cache_lock:
        _refresh_cache_locked()
        return target in _cache["normalized"]


def resolve_path_by_book_key(book_key: str) -> str:
    """把公开标识反查为书库/爬取记录中的物理路径。"""
    key = str(book_key or "").strip().lower()
    if not key:
        return ""
    with _cache_lock:
        _refresh_cache_locked()
        return _cache["key_to_path"].get(key, "")
