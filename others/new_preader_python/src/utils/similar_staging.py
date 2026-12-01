"""
相似书名分组的结果快照。

「相似」按钮每次打开都要扫描全库（约 3 秒），切页面或重启应用后内存缓存
即失效。本模块把分组结果与人工处理进度落到独立文件，下次直接恢复，
并回到上次停留的组；书库内容或相似度阈值变化时快照自动失效，重新计算。

与 dedup_staging.py 完全隔离：去重暂存用于「继续上次去重」，不应被相似
分组覆盖。两者共用 build_snapshot / restore_snapshot 的序列化格式。
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, List, Optional, Set

from src.utils import dedup_staging
from src.utils.file_utils import FileUtils
from src.utils.logger import get_logger

logger = get_logger(__name__)

STAGING_DIR = os.path.join(FileUtils.get_app_data_dir("newreader"), "similar_books")
STAGING_FILE = os.path.join(STAGING_DIR, "staging.json")
_VERSION = 1


def load() -> Optional[Dict[str, Any]]:
    """读取快照；不存在、版本不符或损坏时返回 None。"""
    try:
        with open(STAGING_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or data.get("version") != _VERSION:
            return None
        if not isinstance(data.get("groups"), list):
            return None
        return data
    except FileNotFoundError:
        return None
    except Exception as e:
        logger.error(f"读取相似分组快照失败: {e}")
        return None


def matches(snapshot: Dict[str, Any], library_signature: str,
            threshold: float) -> bool:
    """快照是否仍适用于当前书库与阈值。"""
    return (
        snapshot.get("library_signature") == library_signature
        and abs(float(snapshot.get("threshold", -1)) - round(float(threshold), 2)) < 1e-6
    )


def save(groups: List[Any], threshold: float, library_signature: str,
         state: Optional[Dict[str, Any]] = None) -> bool:
    """原子写入快照。state 为弹窗当前的人工处理进度。"""
    progress = state or {}
    try:
        snapshot = dedup_staging.build_snapshot(
            groups,
            set(progress.get("selected_books") or ()),
            set(progress.get("recommended_selected_books") or ()),
            set(progress.get("skipped_groups") or ()),
            set(progress.get("viewed_groups") or ()),
            int(progress.get("current_group_index", 0) or 0),
            0, 1, False, None,
        )
        snapshot.update({
            "version": _VERSION,
            "source": "similar_books",
            "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "library_signature": library_signature,
            "threshold": round(float(threshold), 2),
        })
        os.makedirs(STAGING_DIR, exist_ok=True)
        tmp_path = STAGING_FILE + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, STAGING_FILE)
        logger.debug(f"相似分组快照已保存: {len(groups)} 组, 阈值 {threshold:.0%}")
        return True
    except Exception as e:
        logger.error(f"保存相似分组快照失败: {e}")
        return False


def clear() -> None:
    """删除快照（书库大幅变动或用户主动重算时调用）。"""
    for path in (STAGING_FILE, STAGING_FILE + ".tmp"):
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception as e:
            logger.debug(f"清除相似分组快照失败: {e}")


def restore(snapshot: Dict[str, Any], books: List[Any]):
    """用当前书库重建分组与处理进度，可直接传给 DuplicateBooksDialog。"""
    return dedup_staging.restore_snapshot(snapshot, books)


def migrate_legacy(library_signature: str) -> bool:
    """迁移旧版本误写进「去重暂存」的相似分组，并清掉那份污染数据。

    旧逻辑在相似模式下也调用 dedup_staging.save_staging，导致点一次相似弹窗
    就覆盖掉「继续上次去重」的数据。这里识别出全为 TITLE_SIMILAR 的旧暂存，
    转成独立快照后清除原文件，让两条流程各自回到正确的数据源。
    """
    if os.path.exists(STAGING_FILE):
        return False
    try:
        legacy = dedup_staging.load_staging()
        if not legacy:
            return False
        entries = legacy.get("groups") or []
        if not entries or any(
            str(e.get("duplicate_type") or "") != "TITLE_SIMILAR" for e in entries
        ):
            return False
        threshold = round(float(entries[0].get("similarity", 0.6) or 0.6), 2)
        legacy.update({
            "version": _VERSION,
            "source": "similar_books",
            "library_signature": library_signature,
            "threshold": threshold,
        })
        os.makedirs(STAGING_DIR, exist_ok=True)
        tmp_path = STAGING_FILE + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(legacy, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, STAGING_FILE)
        dedup_staging.clear_staging()
        logger.info(
            f"已迁移旧去重暂存中的相似分组: {len(entries)} 组, 阈值 {threshold:.0%}"
        )
        return True
    except Exception as e:
        logger.error(f"迁移旧相似分组暂存失败: {e}")
        return False
