"""浏览器书库书籍管理：基于公开 book_key 的安全后端入口。

设计原则：
- 浏览器永远只传 ``book_key``，服务端用 ``resolve_path_by_book_key`` 反查白名单路径；
  任何响应都不下发物理路径与完整 metadata。
- 复用既有 ``Bookshelf`` / ``DatabaseManager`` / ``split_chapters`` / 编辑器注册表，
  不另建一套书库账本。
"""
from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from src.utils.book_identity import resolve_path_by_book_key

# 浏览器可修改字段白名单（绝不含 path / metadata）
EDITABLE_FIELDS = (
    "title", "author", "tags", "categories", "series", "series_index", "reading_status",
)
# 详情可公开字段（在 routes._PORTAL_BOOK_FIELDS 基础上增加只读派生信息）
DETAIL_EXTRA_FIELDS = ("add_date", "file_size", "reading_progress", "device_name", "updated_at")


def resolve_book_row(book_key: str) -> Optional[Dict[str, Any]]:
    """把公开 book_key 解析为 books 表原始行；无效/越界返回 None。"""
    if not book_key or not isinstance(book_key, str):
        return None
    path = resolve_path_by_book_key(book_key.strip())
    if not path:
        return None
    from src.api import db
    return db.get_one("books", path)


def _read_text_limited(path: str, limit_chars: int) -> str:
    """只读取文件前若干字节用于预览/章节标题，避免大书整本载入内存。"""
    limit = max(0, int(limit_chars or 0))
    with open(path, "rb") as f:
        raw = f.read(max(limit * 3, 256 * 1024))
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)[:limit]
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="ignore")[:limit]


def build_book_detail(book_key: str) -> Optional[Dict[str, Any]]:
    """返回单本书的公开详情（含章节数，不含路径与正文）。"""
    row = resolve_book_row(book_key)
    if not row:
        return None
    from src.api import routes
    item = routes._with_public_ids([dict(row)])[0]
    detail = routes._portal_book(routes._with_progress_summary([item])[0])
    try:
        import json
        meta = item.get("metadata")
        parsed = json.loads(meta) if isinstance(meta, str) else (meta or {})
        chapters = (parsed or {}).get("chapters") or []
        detail["chapter_count"] = len(chapters)
    except Exception:
        detail["chapter_count"] = 0
    detail["file_exists"] = os.path.isfile(row.get("path") or "")
    return detail


def update_book_fields(book_key: str, patch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """更新白名单字段并重算 pinyin / search_text / categories，返回公开详情。"""
    row = resolve_book_row(book_key)
    if not row:
        return None
    path = row["path"]
    clean: Dict[str, Any] = {}
    for key in EDITABLE_FIELDS:
        if key in patch and patch[key] is not None:
            value = str(patch[key]).strip()
            if key in ("title", "author") and not value:
                continue
            clean[key] = value
    if not clean:
        return build_book_detail(book_key)

    from src.api import db
    from src.core.database_manager import DatabaseManager, convert_to_pinyin
    from src.core.book_categories import categories_to_storage

    title = clean.get("title", row.get("title") or "")
    author = clean.get("author", row.get("author") or "")
    tags = clean.get("tags", row.get("tags") or "")
    categories_raw = clean.get("categories", row.get("categories") or "")
    categories = categories_to_storage(categories_raw)
    if "categories" in clean:
        clean["categories"] = categories
    if "title" in clean:
        clean["pinyin"] = convert_to_pinyin(title)
    clean["search_text"] = DatabaseManager._build_search_text(
        title, author, clean.get("pinyin", row.get("pinyin") or ""),
        tags, clean.get("categories", row.get("categories") or ""),
    )
    db.update_row("books", path, clean)
    return build_book_detail(book_key)


def delete_book_by_key(book_key: str, delete_file: bool = False) -> Dict[str, Any]:
    """走 Bookshelf.remove_book 统一删除（含回收站与撤销），返回公开结果。"""
    row = resolve_book_row(book_key)
    if not row:
        return {"success": False, "error": "书籍不存在"}
    try:
        from src.core.bookshelf import Bookshelf
        ok = Bookshelf().remove_book(row["path"], delete_file=bool(delete_file),
                                     operation="portal_delete", reason="浏览器书库删除")
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": str(e)}
    return {"success": bool(ok), "error": "" if ok else "删除失败"}


def preview_book(book_key: str, limit_chars: int = 4000) -> Optional[Dict[str, Any]]:
    """返回正文前 N 字与章节目录预览，不泄露物理路径。"""
    row = resolve_book_row(book_key)
    if not row:
        return None
    limit = max(200, min(20000, int(limit_chars or 4000)))
    text = _read_text_limited(row["path"], limit * 3)
    from src.utils.book_typeset import split_chapters
    try:
        chapters = split_chapters(text) or []
    except Exception:
        chapters = []
    return {
        "book_key": book_key,
        "title": row.get("title") or "",
        "author": row.get("author") or "",
        "format": row.get("format") or "",
        "file_size": row.get("file_size") or 0,
        "preview": text[:limit],
        "truncated": len(text) > limit,
        "chapters": [{"title": c.get("title") or "", "index": i}
                     for i, c in enumerate(chapters[:200])],
        "chapter_count": len(chapters),
    }


def chapters_of_book(book_key: str, q: str = "") -> Optional[Dict[str, Any]]:
    """按标题搜索一本书的章节（用于阅读器搜索章节与书库预览）。"""
    row = resolve_book_row(book_key)
    if not row:
        return None
    from src.utils.book_typeset import split_chapters
    text = _read_text_limited(row["path"], 20 * 1024 * 1024)
    try:
        chapters = split_chapters(text) or []
    except Exception:
        chapters = []
    keyword = (q or "").strip().casefold()
    items = []
    for i, ch in enumerate(chapters):
        title = str(ch.get("title") or "")
        if keyword and keyword not in title.casefold():
            continue
        items.append({"index": i, "title": title,
                      "length": len(str(ch.get("content") or ""))})
    return {"book_key": book_key, "total": len(chapters), "count": len(items), "items": items}


def editor_url_for_book(book_key: str, req_host: str = "") -> Optional[Dict[str, Any]]:
    """复用编辑器注册表为指定书启动/复用浏览器编辑器，返回可访问 URL。"""
    row = resolve_book_row(book_key)
    if not row:
        return None
    path = row["path"]
    if not os.path.isfile(path):
        return {"success": False, "error": "书籍文件不存在"}
    try:
        from src.utils.browser_reader_server_manager import _ensure_http_editor
        url = _ensure_http_editor(path, req_host)
        if not url:
            return {"success": False, "error": "编辑器启动失败"}
        return {"success": True, "url": url, "title": row.get("title") or ""}
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": str(e)}


def open_system_editor_for_book(book_key: str) -> Optional[Dict[str, Any]]:
    """用电脑系统默认文本编辑器打开指定书籍，复用 Python 端系统编辑器入口。"""
    row = resolve_book_row(book_key)
    if not row:
        return None
    path = row["path"]
    if not os.path.isfile(path):
        return {"success": False, "error": "书籍文件不存在"}
    try:
        from src.utils.file_helpers import open_in_system_editor
        ok = open_in_system_editor(path)
        if not ok:
            return {"success": False, "error": "系统编辑器打开失败"}
        return {"success": True, "title": row.get("title") or ""}
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": str(e)}
