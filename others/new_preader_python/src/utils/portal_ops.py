"""浏览器书库运维服务：爬取管理 / 合并 / 补足缺失章节。

全部以公开 book_key 或站点 id 寻址；服务端解析真实文件路径后复用核心层
``Bookshelf`` / ``split_chapters`` / ``extract_chapter_number``，
不另建账本、不下发物理路径。
"""
from __future__ import annotations

import os
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from src.utils.book_identity import book_key_for_path, resolve_path_by_book_key
from src.utils.portal_book_management import _read_text_limited, resolve_book_row


def _safe_path_for_key(book_key: str) -> Optional[str]:
    row = resolve_book_row(book_key)
    return row.get("path") if row else None


def portal_crawl_sites() -> Dict[str, Any]:
    """只返回网站公开字段，不暴露 storage_folder / proxy 配置。"""
    from src.api import db
    try:
        rows = db.query_paginated("websites", "", 1, 300, 0)[0]
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": str(e)}
    fields = ("id", "name", "status", "url", "tags", "parser", "rating")
    return {"success": True, "items": [{k: r[k] for k in fields if k in r} for r in rows]}


def portal_crawl_history(limit: int = 30) -> Dict[str, Any]:
    """最近爬取历史，path 只转成 book_key 下发。"""
    from src.api import db
    limit = max(1, min(100, int(limit or 30)))
    try:
        rows = db.query_paginated("crawls", "", 1, limit, 0)[0]
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": str(e)}
    fields = ("id", "novel_title", "novel_id", "status", "crawl_time",
              "chapter_count", "last_chapter_title", "error_message", "file_size")
    items = []
    for r in rows:
        item = {k: r[k] for k in fields if k in r}
        fp = r.get("file_path") or ""
        item["book_key"] = book_key_for_path(fp) if fp else ""
        items.append(item)
    return {"success": True, "items": items}


def portal_merge_books(book_keys: List[str], new_title: str = "",
                       new_author: str = "", new_tags: str = "") -> Dict[str, Any]:
    """按顺序合并多本白名单书籍，复用 Bookshelf.merge_books（可撤销）。"""
    if not isinstance(book_keys, list) or len(book_keys) < 2:
        return {"success": False, "error": "请至少选择 2 本书籍"}
    paths = []
    for key in book_keys:
        path = _safe_path_for_key(str(key))
        if not path:
            return {"success": False, "error": "存在无效书籍标识"}
        paths.append(path)
    if len(set(paths)) != len(paths):
        return {"success": False, "error": "合并列表含重复书籍"}
    title = (new_title or "").strip()
    if not title:
        from src.api import routes
        row = resolve_book_row(str(book_keys[0]))
        title = (row or {}).get("title") or "合并书籍"
    try:
        from src.core.bookshelf import Bookshelf
        from src.api import routes
        book = Bookshelf().merge_books(paths, title, new_author or "", new_tags or "")
        if book is None:
            return {"success": False, "error": "合并失败"}
        return {"success": True, "book": routes._portal_book(routes._with_public_ids([book.to_dict()])[0])}
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": str(e)}


def _chapter_number(title: str) -> Optional[int]:
    from src.utils.book_typeset import extract_chapter_number
    try:
        info = extract_chapter_number(title)
        return int(info[0]) if info else None
    except Exception:
        return None


def _chapters_with_numbers(path: str) -> Tuple[List[Dict[str, Any]], Dict[int, Dict[str, Any]]]:
    from src.utils.book_typeset import split_chapters
    text = _read_text_limited(path, 20 * 1024 * 1024)
    try:
        chapters = split_chapters(text) or []
    except Exception:
        chapters = []
    numbered: Dict[int, Dict[str, Any]] = {}
    entries: List[Dict[str, Any]] = []
    for idx, ch in enumerate(chapters):
        title = str(ch.get("title") or "")
        num = _chapter_number(title)
        entry = {"index": idx, "title": title, "number": num,
                 "content": str(ch.get("content") or "")}
        entries.append(entry)
        if num is not None and num not in numbered:
            numbered[num] = entry
    return entries, numbered


def portal_fill_missing_analyze(target_key: str, candidate_keys: List[str]) -> Dict[str, Any]:
    """分析目标书缺失章节，并匹配候选书中可补齐的章节。"""
    target_path = _safe_path_for_key(str(target_key))
    if not target_path:
        return {"success": False, "error": "目标书籍不存在"}
    target_entries, target_map = _chapters_with_numbers(target_path)
    nums = sorted(n for n in target_map if n is not None)
    missing = [i for i in range(nums[0], nums[-1] + 1) if i not in target_map] if nums else []
    row = resolve_book_row(str(target_key)) or {}
    candidates = []
    for key in (candidate_keys or []):
        path = _safe_path_for_key(str(key))
        if not path or path == target_path:
            continue
        _, cmap = _chapters_with_numbers(path)
        matched = [n for n in missing if n in cmap]
        crow = resolve_book_row(str(key)) or {}
        candidates.append({"book_key": key, "title": crow.get("title") or "",
                           "matched": matched, "matched_count": len(matched)})
    return {
        "success": True,
        "target": {"book_key": target_key, "title": row.get("title") or "",
                   "chapter_count": len(target_entries),
                   "range": [nums[0], nums[-1]] if nums else []},
        "missing": missing,
        "candidates": candidates,
    }


def portal_fill_missing_execute(target_key: str, candidate_keys: List[str],
                                new_title: str = "") -> Dict[str, Any]:
    """把候选书中匹配的缺失章节按章号补入目标书，产出新文件并登记书库。"""
    target_path = _safe_path_for_key(str(target_key))
    if not target_path:
        return {"success": False, "error": "目标书籍不存在"}
    target_entries, target_map = _chapters_with_numbers(target_path)
    nums = sorted(n for n in target_map if n is not None)
    if not nums:
        return {"success": False, "error": "目标书未识别到带编号的章节"}
    missing = set(i for i in range(nums[0], nums[-1] + 1) if i not in target_map)
    if not missing:
        return {"success": False, "error": "目标书没有缺失章节"}

    fill_map: Dict[int, Dict[str, Any]] = {}
    for key in (candidate_keys or []):
        path = _safe_path_for_key(str(key))
        if not path or path == target_path:
            continue
        _, cmap = _chapters_with_numbers(path)
        for n in missing:
            if n not in fill_map and n in cmap:
                fill_map[n] = cmap[n]

    if not fill_map:
        return {"success": False, "error": "候选书中未找到可补齐的章节"}

    # 按章号升序输出：目标章 + 补入章，不覆盖原文件（可回退、可撤销）
    pieces = []
    for n in sorted(set(nums) | set(fill_map)):
        ch = fill_map.get(n) or target_map.get(n)
        if not ch:
            continue
        body = ch["content"].strip()
        if body:
            pieces.append(f"## {ch['title']}\n\n{body}\n")
    if not pieces:
        return {"success": False, "error": "没有可写入的章节内容"}
    target_row = resolve_book_row(str(target_key)) or {}
    base_title = (new_title or "").strip() or (target_row.get("title") or "书籍")
    stem = os.path.splitext(os.path.basename(target_path))[0][:80]
    out_name = f"{stem}_补足{len(fill_map)}章_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
    out_path = os.path.join(os.path.dirname(target_path), out_name)
    try:
        with open(out_path, "w", encoding="utf-8") as f:
            f.write((new_title or base_title) + "\n\n" + "\n".join(pieces))
        from src.core.bookshelf import Bookshelf
        from src.api import routes
        book = Bookshelf().add_book(out_path, title=base_title,
                                    tags=target_row.get("tags") or "补足章节")
        if book is None:
            return {"success": False, "error": "补足文件已生成但入库失败"}
        return {
            "success": True,
            "filled": sorted(fill_map),
            "filled_count": len(fill_map),
            "book": routes._portal_book(routes._with_public_ids([book.to_dict()])[0]),
        }
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": str(e)}


# ---------------------------------------------------------------------------
# N11.2 补充：浏览器标签页监听（复用 BrowserTabMonitor 单一真源）
# ---------------------------------------------------------------------------
import threading
import time as _time
from collections import deque

_MONITOR_LOCK = threading.Lock()
_MONITOR = None
_MONITOR_EVENTS: deque = deque(maxlen=300)
_MONITOR_SEEN: set = set()


def _on_tab_detected(info: Dict[str, Any]) -> None:
    """标签页监听到书籍 ID：去重、关闭该标签页，再写入队列供浏览器轮询读取。"""
    cfg = info.get("site_config") or {}
    site_id = cfg.get("id")
    novel_id = str(info.get("novel_id") or "").strip()
    url = str(info.get("url") or "").strip()
    if not site_id or not novel_id:
        return
    dedup_key = (str(site_id), novel_id)
    with _MONITOR_LOCK:
        if dedup_key in _MONITOR_SEEN:
            return
        _MONITOR_SEEN.add(dedup_key)
        monitor = _MONITOR
    # 关闭标签走 AppleScript，可能耗时，不能在锁内执行，避免阻塞 poll/stop
    tab_closed = False
    close_error = ""
    if url and monitor is not None:
        try:
            tab_closed = bool(monitor.close_tab(url))
        except Exception as e:  # noqa: BLE001
            close_error = str(e)
    with _MONITOR_LOCK:
        _MONITOR_EVENTS.append({
            "site_id": site_id,
            "site_name": str(info.get("site_name") or cfg.get("name") or ""),
            "novel_id": novel_id,
            "title": str(info.get("title") or ""),
            "url": url,
            "tab_closed": tab_closed,
            "close_error": close_error,
            "detected_at": _time.time(),
        })


def start_tab_monitor(interval: float = 5.0, browser_type: str = "chrome") -> Dict[str, Any]:
    """启动/复用浏览器标签监听：真实抓取标签、提取书籍 ID 并关闭对应标签。"""
    global _MONITOR
    btype = str(browser_type or "chrome").strip().lower()
    if btype not in ("chrome", "safari", "brave", "firefox"):
        return {"success": False, "error": "不支持的浏览器类型"}
    with _MONITOR_LOCK:
        if _MONITOR is not None and _MONITOR.is_monitoring():
            return {"success": True, "monitoring": True, "message": "监听已在进行中"}
        from src.utils.browser_tab_monitor import BrowserTabMonitor
        try:
            iv = max(1, min(30, int(float(interval or 5))))
        except (TypeError, ValueError):
            iv = 5
        _MONITOR = BrowserTabMonitor(on_url_detected=_on_tab_detected, browser_type=btype)
        # portal 侧由用户显式停止，避免桌面端“空闲超时”配置在看书途中自动断开监听
        _MONITOR._read_idle_timeout_config = lambda: 0
        _MONITOR_SEEN.clear()
        _MONITOR_EVENTS.clear()
        _MONITOR.start_monitoring(interval=iv)
        return {"success": True, "monitoring": True, "interval": iv, "browser_type": btype}


def stop_tab_monitor() -> Dict[str, Any]:
    global _MONITOR
    with _MONITOR_LOCK:
        if _MONITOR is not None:
            try:
                _MONITOR.stop_monitoring()
            except Exception:  # noqa: BLE001
                pass
            _MONITOR = None
        return {"success": True, "monitoring": False}


def portal_crawl_succeeded_ids(site_id: Any, novel_ids: Any) -> Dict[str, Any]:
    """按每个 novel_id 在该站的最新爬取历史判定是否爬取成功。"""
    from src.api import db
    try:
        sid = int(site_id)
    except (TypeError, ValueError):
        return {"success": False, "error": "site_id 无效"}
    ids = []
    for raw in (novel_ids or []):
        val = str(raw).strip()
        if val and val not in ids:
            ids.append(val)
    if not ids:
        return {"success": True, "succeeded": [], "unsucceeded": []}

    placeholders = ",".join("?" for _ in ids)
    conn = db.get_conn()
    try:
        rows = conn.execute(
            f"SELECT novel_id, status FROM crawl_history "
            f"WHERE site_id = ? AND novel_id IN ({placeholders}) ORDER BY id DESC",
            (sid, *ids),
        ).fetchall()
    finally:
        conn.close()
    latest = {}
    for r in rows:
        nid = str(r["novel_id"] or "").strip()
        if nid and nid not in latest:
            latest[nid] = str(r["status"] or "").strip().lower()
    succeeded = [nid for nid in ids if latest.get(nid) == "success"]
    unsucceeded = [nid for nid in ids if latest.get(nid) != "success"]
    return {"success": True, "succeeded": succeeded, "unsucceeded": unsucceeded}


def poll_tab_monitor() -> Dict[str, Any]:
    """取出自上次轮询以来新监听到的书籍 ID（公开字段，不含站点内部配置）。"""
    with _MONITOR_LOCK:
        items = list(_MONITOR_EVENTS)
        _MONITOR_EVENTS.clear()
        monitoring = bool(_MONITOR is not None and _MONITOR.is_monitoring())
    return {"success": True, "monitoring": monitoring, "detected": items}
