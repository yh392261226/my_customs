#!/usr/bin/env python3
"""回填历史已合并书籍丢失的阅读进度。

合并会新建书籍并删除源书，H33.1 之前的合并没有迁移源书进度；源书的
reading_history / book_metadata / bookmarks 仍保存在回收站快照里。本脚本
扫描合并批次并按快照回填到现存合并产物，默认只预览、不写库。

用法：
    python scripts/backfill_merged_reading_progress.py
    python scripts/backfill_merged_reading_progress.py --apply --backup /tmp/nr_backup.db
"""
from __future__ import annotations

import argparse
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from src.api import db  # noqa: E402
from src.core.merged_reading_progress import (  # noqa: E402
    apply_backfill,
    collect_backfill_candidates,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="实际写库（默认只预览）")
    parser.add_argument("--backup", default="", help="写库前备份数据库到指定路径")
    args = parser.parse_args()

    db_path = db.get_db_path()
    candidates = collect_backfill_candidates(db_path)
    print(f"可回填候选: {len(candidates)} 条")
    for item in candidates:
        print(
            f"  批次={item['batch_id']} 进度={item['progress']:.3f} "
            f"源={item['source_path']} -> 目标={item['target_path']}"
        )
    if not args.apply:
        print("预览模式，未写库。确认后加 --apply 执行。")
        return 0
    applied = apply_backfill(db_path, candidates, backup_path=args.backup or None)
    print(f"已回填: {applied} 条" + (f"，备份: {args.backup}" if args.backup else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
