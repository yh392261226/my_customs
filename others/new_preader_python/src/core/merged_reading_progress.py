"""合并产物的阅读进度与书签迁移。

合并会生成新的 ``book_path`` 并删除源书；源书的 ``reading_history`` /
``book_metadata`` / ``bookmarks`` 会被回收站快照后从活表移除，新书因此失去
「上次阅读位置」。本模块在删除源书之前，把最近阅读的源书进度按合并正文分段
映射到新路径，并迁移各源书书签，避免用户重新找位置。
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

from src.utils.book_title_utils import normalize_book_title
from src.utils.logger import get_logger

logger = get_logger(__name__)

_SNIPPET_LEN = 24
_MIN_ANCHOR_LEN = 4


def _find_compact(haystack: str, needle: str) -> int:
    """忽略空白地在 ``haystack`` 中查找 ``needle``，返回原文起始下标。"""
    chars: List[str] = []
    indices: List[int] = []
    for idx, ch in enumerate(haystack):
        if not ch.isspace():
            chars.append(ch)
            indices.append(idx)
    pos = "".join(chars).find(needle)
    return indices[pos] if pos >= 0 else -1


def map_source_position(
    source_position: int,
    source_content: str,
    segment_text: str,
    segment_offset: int = 0,
    anchor_text: str = "",
) -> int:
    """把源书字符偏移映射到合并正文中的字符偏移（纯函数）。

    优先级：``anchor_text`` 精确匹配 → 源位置附近片段在对应分段内定位 →
    段内按比例折算。合并时源书正文会被 ``typeset_body`` 重排，因此不能
    直接复制源书偏移或整本百分比。
    """
    seg_len = len(segment_text or "")
    src = source_content or ""
    src_len = len(src)
    if seg_len == 0:
        return max(0, int(segment_offset))
    pos = max(0, min(int(source_position or 0), src_len))

    anchor = str(anchor_text or "").strip()
    if len(anchor) >= _MIN_ANCHOR_LEN:
        idx = segment_text.find(anchor)
        if idx >= 0:
            return int(segment_offset) + idx

    snippet = "".join(src[pos:pos + _SNIPPET_LEN].split())
    if len(snippet) >= _MIN_ANCHOR_LEN:
        idx = _find_compact(segment_text, snippet)
        if idx >= 0:
            return int(segment_offset) + idx

    prefix = "".join(src[max(0, pos - 12):pos].split())
    if len(prefix) >= _MIN_ANCHOR_LEN:
        idx = _find_compact(segment_text, prefix)
        if idx >= 0:
            return int(segment_offset) + min(seg_len, idx + len(prefix))

    ratio = (pos / src_len) if src_len > 0 else 0.0
    return int(segment_offset) + int(seg_len * ratio)


def _json_dict(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
            return dict(data) if isinstance(data, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def _parse_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _parse_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _fetch_source_rows(
    conn: sqlite3.Connection, paths: Sequence[str]
) -> tuple:
    """一次性读出源书的元数据、阅读历史与书签（供删除前快照）。"""
    if not paths:
        return {}, {}, {}
    placeholders = ", ".join("?" for _ in paths)
    meta_rows = conn.execute(
        f"SELECT book_path, user_id, metadata, last_updated FROM book_metadata "
        f"WHERE book_path IN ({placeholders})", paths
    ).fetchall()
    history_rows = conn.execute(
        f"SELECT book_path, read_date, duration, pages_read, user_id, "
        f"reading_progress, total_pages, word_count FROM reading_history "
        f"WHERE book_path IN ({placeholders}) ORDER BY read_date DESC", paths
    ).fetchall()
    try:
        bookmark_rows = conn.execute(
            f"SELECT book_path, position, note, timestamp, created_date, "
            f"anchor_text, anchor_hash, user_id FROM bookmarks "
            f"WHERE book_path IN ({placeholders})", paths
        ).fetchall()
    except sqlite3.OperationalError:
        bookmark_rows = []
    return meta_rows, history_rows, bookmark_rows


def _pick_latest_progress(
    meta_rows: Sequence[Any],
    history_rows: Sequence[Any],
) -> Optional[Dict[str, Any]]:
    """按用户挑出最近阅读且有进度的源书（元数据优先，阅读历史兜底）。"""
    latest: Dict[int, Dict[str, Any]] = {}
    for row in history_rows:
        user_id = int(row["user_id"] or 0)
        progress = _parse_float(row["reading_progress"])
        position = _parse_int(row["pages_read"])
        if progress <= 0 and position <= 0:
            continue
        stamp = str(row["read_date"] or "")
        candidate = latest.get(user_id)
        if candidate and candidate["stamp"] >= stamp:
            continue
        latest[user_id] = {
            "path": row["book_path"],
            "user_id": user_id,
            "stamp": stamp,
            "meta": {},
            "progress": progress,
            # reading_history 没有字符偏移，不能用 pages_read 冒充字符位置
            "position": 0,
            "current_page": _parse_int(row["pages_read"]),
            "total_pages": _parse_int(row["total_pages"]),
            "word_count": _parse_int(row["word_count"]),
            "duration": _parse_int(row["duration"]),
        }
    for row in meta_rows:
        meta = _json_dict(row["metadata"])
        user_id = int(row["user_id"] or 0)
        progress = _parse_float(meta.get("reading_progress"))
        position = _parse_int(meta.get("current_position"))
        if progress <= 0 and position <= 0:
            continue
        stamp = str(
            meta.get("last_read_date") or meta.get("updated_at")
            or row["last_updated"] or ""
        )
        candidate = latest.get(user_id)
        if candidate and candidate["stamp"] > stamp:
            continue
        latest[user_id] = {
            "path": row["book_path"],
            "user_id": user_id,
            "stamp": stamp,
            "meta": meta,
            "progress": progress,
            "position": position,
            "current_page": _parse_int(meta.get("current_page")),
            "total_pages": _parse_int(meta.get("total_pages")),
            "word_count": _parse_int(meta.get("word_count")),
            "duration": _parse_int(meta.get("reading_time")),
        }
    if not latest:
        return None
    # 多用户时取最近活跃的一位作为合并产物主进度；其余用户进度同样写入
    return max(latest.values(), key=lambda item: item["stamp"])


def migrate_merge_reading_progress(
    db_manager: Any,
    *,
    source_segments: Sequence[Dict[str, Any]],
    merged_path: str,
    merged_title: str,
    merged_content: str,
    merged_author: str = "",
    merged_format: str = ".txt",
) -> Dict[str, Any]:
    """删除源书前，把源书进度与书签映射到合并产物并落库。

    ``source_segments`` 每项包含 ``path`` / ``raw_content`` / ``typeset`` /
    ``offset``；异常只记日志不抛出，避免阻断合并本身。
    """
    result: Dict[str, Any] = {
        "migrated_progress": False, "source_path": "",
        "mapped_position": 0, "mapped_progress": 0.0, "migrated_bookmarks": 0,
    }
    if not merged_path or not source_segments:
        return result
    segment_by_path = {
        str(seg.get("path") or ""): seg for seg in source_segments if seg.get("path")
    }
    merged_len = len(merged_content or "")
    try:
        with sqlite3.connect(db_manager.db_path) as conn:
            conn.row_factory = sqlite3.Row
            meta_rows, history_rows, bookmark_rows = _fetch_source_rows(
                conn, list(segment_by_path)
            )
            latest = _pick_latest_progress(meta_rows, history_rows)
            if latest is None:
                return result
            seg = segment_by_path.get(latest["path"])
            if seg is None:
                return result

            now = datetime.now().isoformat()
            src_content = seg.get("raw_content") or ""
            # 仅靠 reading_history 百分比、无字符偏移时，按源书长度推导等效偏移
            effective_pos = latest["position"]
            if effective_pos <= 0 and latest["progress"] > 0:
                effective_pos = int(latest["progress"] * len(src_content))
            mapped_pos = map_source_position(
                effective_pos,
                src_content,
                seg.get("typeset") or "",
                int(seg.get("offset") or 0),
                anchor_text=str(latest["meta"].get("anchor_text") or ""),
            )
            mapped_pos = max(0, min(mapped_pos, merged_len))
            mapped_progress = (
                min(1.0, mapped_pos / merged_len) if merged_len > 0
                else min(1.0, max(0.0, latest["progress"]))
            )
            mapped_page = max(1, int(mapped_progress * latest["total_pages"])) \
                if latest["total_pages"] > 0 else max(1, latest["current_page"])

            # 逐用户写入合并产物的进度元数据与阅读历史
            for row in meta_rows:
                meta = _json_dict(row["metadata"])
                progress = _parse_float(meta.get("reading_progress"))
                position = _parse_int(meta.get("current_position"))
                if progress <= 0 and position <= 0:
                    continue
                user_id = int(row["user_id"] or 0)
                src_seg = segment_by_path.get(row["book_path"], seg)
                pos = map_source_position(
                    position,
                    src_seg.get("raw_content") or "",
                    src_seg.get("typeset") or "",
                    int(src_seg.get("offset") or 0),
                    anchor_text=str(meta.get("anchor_text") or ""),
                ) if row["book_path"] == latest["path"] else mapped_pos
                pos = max(0, min(pos, merged_len))
                frac = min(1.0, pos / merged_len) if merged_len > 0 else progress
                new_meta = dict(meta)
                new_meta.update({
                    "path": merged_path,
                    "title": merged_title,
                    "author": merged_author or meta.get("author", ""),
                    "format": merged_format or meta.get("format", ".txt"),
                    "current_position": pos,
                    "reading_progress": frac,
                    "current_page": max(1, int(frac * max(1, _parse_int(meta.get("total_pages"))))),
                })
                conn.execute(
                    "INSERT OR REPLACE INTO book_metadata "
                    "(book_path, user_id, metadata, last_updated) VALUES (?, ?, ?, ?)",
                    (merged_path, user_id,
                     json.dumps(new_meta, ensure_ascii=False), now),
                )
                conn.execute(
                    "INSERT INTO reading_history "
                    "(book_path, read_date, duration, pages_read, user_id, "
                    "reading_progress, total_pages, word_count) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (merged_path, str(meta.get("last_read_date") or now),
                     0, new_meta["current_page"], user_id, frac,
                     _parse_int(meta.get("total_pages")),
                     _parse_int(meta.get("word_count"))),
                )

            # 源书没有元数据但有阅读历史时，至少补一条合并产物的历史与进度
            if not any(
                _parse_float(_json_dict(r["metadata"]).get("reading_progress")) > 0
                for r in meta_rows
            ):
                new_meta = {
                    "path": merged_path, "title": merged_title,
                    "author": merged_author, "format": merged_format,
                    "current_position": mapped_pos,
                    "reading_progress": mapped_progress,
                    "current_page": mapped_page,
                    "total_pages": latest["total_pages"],
                    "word_count": latest["word_count"],
                    "last_read_date": latest["stamp"] or now,
                }
                conn.execute(
                    "INSERT OR REPLACE INTO book_metadata "
                    "(book_path, user_id, metadata, last_updated) VALUES (?, ?, ?, ?)",
                    (merged_path, latest["user_id"],
                     json.dumps(new_meta, ensure_ascii=False), now),
                )
                conn.execute(
                    "INSERT INTO reading_history "
                    "(book_path, read_date, duration, pages_read, user_id, "
                    "reading_progress, total_pages, word_count) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (merged_path, latest["stamp"] or now, latest["duration"],
                     mapped_page, latest["user_id"], mapped_progress,
                     latest["total_pages"], latest["word_count"]),
                )

            # 迁移书签锚点
            try:
                bm_columns = {
                    row[1] for row in conn.execute("PRAGMA table_info(bookmarks)")
                }
                has_anchor = {"anchor_text", "anchor_hash"}.issubset(bm_columns)
            except sqlite3.OperationalError:
                has_anchor = False
            for row in bookmark_rows:
                src_seg = segment_by_path.get(row["book_path"])
                if src_seg is None:
                    continue
                anchor = str(row["anchor_text"] or "")
                pos = map_source_position(
                    _parse_int(row["position"]),
                    src_seg.get("raw_content") or "",
                    src_seg.get("typeset") or "",
                    int(src_seg.get("offset") or 0),
                    anchor_text=anchor,
                )
                pos = max(0, min(pos, merged_len))
                if has_anchor:
                    conn.execute(
                        "INSERT INTO bookmarks (book_path, position, note, timestamp, "
                        "created_date, anchor_text, anchor_hash, user_id) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (merged_path, str(pos), row["note"] or "",
                         row["timestamp"], row["created_date"],
                         anchor, row["anchor_hash"] or "", int(row["user_id"] or 0)),
                    )
                else:
                    conn.execute(
                        "INSERT INTO bookmarks (book_path, position, note, timestamp, "
                        "created_date, user_id) VALUES (?, ?, ?, ?, ?, ?)",
                        (merged_path, str(pos), row["note"] or "",
                         row["timestamp"], row["created_date"],
                         int(row["user_id"] or 0)),
                    )
                result["migrated_bookmarks"] += 1

            conn.commit()
            result.update({
                "migrated_progress": True,
                "source_path": latest["path"],
                "mapped_position": mapped_pos,
                "mapped_progress": mapped_progress,
            })
            logger.info(
                f"已迁移合并阅读进度: {latest['path']} -> {merged_path}, "
                f"位置 {latest['position']} -> {mapped_pos}, "
                f"进度 {mapped_progress:.3f}, 书签 {result['migrated_bookmarks']} 条"
            )
    except Exception as exc:
        logger.error(f"迁移合并阅读进度失败（不阻断合并）: {merged_path}: {exc}")
    return result


# ─── 历史已合并书籍回填 ─────────────────────────────────────────────

MERGE_OPERATIONS = ("merge", "batch_merge", "crawler_merge")


def _read_book_text(path: str) -> str:
    for encoding in ("utf-8", "utf-16", "gb18030"):
        try:
            with open(path, "r", encoding=encoding) as handle:
                return handle.read()
        except (OSError, UnicodeError):
            continue
    return ""


def _merged_has_progress(conn: sqlite3.Connection, path: str) -> bool:
    row = conn.execute(
        "SELECT metadata FROM book_metadata WHERE book_path = ?", (path,)
    ).fetchone()
    if row and _parse_float(_json_dict(row["metadata"]).get("reading_progress")) > 0:
        return True
    return conn.execute(
        "SELECT 1 FROM reading_history WHERE book_path = ? LIMIT 1", (path,)
    ).fetchone() is not None


def collect_backfill_candidates(db_path: str) -> List[Dict[str, Any]]:
    """扫描回收站合并批次，找出可回填阅读进度的现存合并产物（只读）。"""
    candidates: List[Dict[str, Any]] = []
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        try:
            batches = conn.execute(
                "SELECT * FROM recycle_batches WHERE operation IN (?, ?, ?) AND undone = 0",
                MERGE_OPERATIONS,
            ).fetchall()
        except sqlite3.OperationalError:
            return candidates
        items_by_batch: Dict[str, List[Dict[str, Any]]] = {}
        for row in conn.execute("SELECT * FROM recycle_items"):
            items_by_batch.setdefault(row["batch_id"], []).append(dict(row))

        live_books = {
            row["path"]: dict(row)
            for row in conn.execute("SELECT path, title, author FROM books")
        }
        if not live_books:
            return candidates
        merged_sources = [
            dict(row) for row in conn.execute(
                "SELECT site_id, novel_id, novel_title, merged_file_path "
                "FROM merged_book_sources"
            )
        ]

        for batch in batches:
            items = items_by_batch.get(batch["batch_id"]) or []
            if not items:
                continue
            rels = [_json_dict(item.get("related_rows")) for item in items]
            latest = None
            for rel in rels:
                picked = _pick_latest_progress(
                    rel.get("book_metadata") or [], rel.get("reading_history") or []
                )
                if picked and (latest is None or picked["stamp"] >= latest["stamp"]):
                    latest = picked
            if latest is None or latest["progress"] <= 0:
                continue

            # 反查合并产物：优先 created_paths，其次 merged_book_sources，最后批次备注
            targets = set()
            extra = _json_dict(batch["extra"])
            for path in extra.get("created_paths") or []:
                if path in live_books:
                    targets.add(str(path))
            source_ids = {
                (str(r.get("site_id") or ""), str(r.get("novel_id") or ""))
                for rel in rels for r in (rel.get("crawl_history") or [])
            }
            source_cores = {
                normalize_book_title(str(r.get("novel_title") or ""))
                for rel in rels for r in (rel.get("crawl_history") or [])
                if r.get("novel_title")
            }
            for ms in merged_sources:
                target = str(ms.get("merged_file_path") or "")
                if target not in live_books:
                    continue
                if (str(ms.get("site_id") or ""), str(ms.get("novel_id") or "")) in source_ids:
                    targets.add(target)
                elif normalize_book_title(str(ms.get("novel_title") or "")) in source_cores:
                    targets.add(target)
            note = str(batch["note"] or "")
            if note.startswith("合并为 "):
                wanted = normalize_book_title(note[4:])
                for path, book in live_books.items():
                    if wanted and normalize_book_title(str(book.get("title") or "")) == wanted:
                        targets.add(path)

            bookmarks = [
                dict(bm) for rel in rels
                for bm in (rel.get("bookmarks") or [])
            ]
            for target in sorted(targets):
                if _merged_has_progress(conn, target):
                    continue
                candidates.append({
                    "batch_id": batch["batch_id"],
                    "target_path": target,
                    "target_title": live_books[target].get("title") or "",
                    "source_path": latest["path"],
                    "progress": latest["progress"],
                    "stamp": latest["stamp"],
                    "user_id": latest["user_id"],
                    "total_pages": latest["total_pages"],
                    "word_count": latest["word_count"],
                    "anchor_text": str(latest["meta"].get("anchor_text") or ""),
                    "bookmarks": bookmarks,
                })
    return candidates


def apply_backfill(
    db_path: str,
    candidates: Sequence[Dict[str, Any]],
    *,
    backup_path: Optional[str] = None,
) -> int:
    """把候选历史进度写回现存合并产物；返回实际回填条数（幂等）。"""
    if not candidates:
        return 0
    if backup_path:
        with sqlite3.connect(db_path) as source, sqlite3.connect(backup_path) as target:
            source.backup(target)
    applied = 0
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        for item in candidates:
            target = str(item.get("target_path") or "")
            if not target or _merged_has_progress(conn, target):
                continue
            merged_text = _read_book_text(target)
            merged_len = len(merged_text)
            progress = min(1.0, max(0.0, _parse_float(item.get("progress"))))
            anchor = str(item.get("anchor_text") or "")
            if len(anchor) >= _MIN_ANCHOR_LEN and anchor in merged_text:
                mapped_pos = merged_text.find(anchor)
                if merged_len > 0:
                    progress = min(1.0, mapped_pos / merged_len)
            else:
                mapped_pos = int(progress * merged_len)
            total_pages = _parse_int(item.get("total_pages"))
            now = datetime.now().isoformat()
            stamp = str(item.get("stamp") or now)
            user_id = _parse_int(item.get("user_id"))
            meta = {
                "path": target,
                "title": str(item.get("target_title") or os.path.basename(target)),
                "current_position": mapped_pos,
                "current_page": max(1, int(progress * total_pages)) if total_pages > 0 else 1,
                "reading_progress": progress,
                "total_pages": total_pages,
                "word_count": _parse_int(item.get("word_count")),
                "last_read_date": stamp,
            }
            conn.execute(
                "INSERT OR REPLACE INTO book_metadata "
                "(book_path, user_id, metadata, last_updated) VALUES (?, ?, ?, ?)",
                (target, user_id, json.dumps(meta, ensure_ascii=False), now),
            )
            conn.execute(
                "INSERT INTO reading_history "
                "(book_path, read_date, duration, pages_read, user_id, "
                "reading_progress, total_pages, word_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (target, stamp, 0, meta["current_page"], user_id,
                 progress, total_pages, meta["word_count"]),
            )
            try:
                has_anchor = {"anchor_text", "anchor_hash"}.issubset(
                    {r[1] for r in conn.execute("PRAGMA table_info(bookmarks)")}
                )
            except sqlite3.OperationalError:
                has_anchor = False
            if has_anchor:
                for bm in item.get("bookmarks") or []:
                    bm_anchor = str(bm.get("anchor_text") or "")
                    if len(bm_anchor) < _MIN_ANCHOR_LEN or bm_anchor not in merged_text:
                        continue
                    conn.execute(
                        "INSERT INTO bookmarks (book_path, position, note, timestamp, "
                        "created_date, anchor_text, anchor_hash, user_id) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (target, str(merged_text.find(bm_anchor)), bm.get("note") or "",
                         bm.get("timestamp"), bm.get("created_date"), bm_anchor,
                         bm.get("anchor_hash") or "", _parse_int(bm.get("user_id"))),
                    )
            applied += 1
        conn.commit()
    return applied
