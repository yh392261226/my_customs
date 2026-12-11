"""文件覆盖快照服务（N2 / P2.15；同时是 P2.26 要求的公共组件）。

补章、繁简转换、重排等「原地覆盖」操作无法靠回收站条目还原文件内容：
``RecycleBin`` 默认不动文件位置。本服务在覆盖前把原文件复制到
``<config_dir>/backups/files/<operation_id>/``，记录 SHA256，撤销时逐项
写回并校验哈希；任何一项失败都进入报告，不静默跳过（对应风险 R4）。

复用 ``FileUtils`` 的目录/复制/哈希能力，备份根目录可注入以便测试。
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from src.utils.file_utils import FileUtils
from src.utils.logger import get_logger

logger = get_logger(__name__)


def default_backup_root() -> str:
    """从配置目录派生默认备份根目录；配置不可用时回退到约定路径。"""
    try:
        from src.config.config_manager import ConfigManager

        config = ConfigManager.get_instance().get_config()
        config_dir = config.get("paths", {}).get(
            "config_dir", "~/.config/new_preader"
        )
    except Exception:
        config_dir = "~/.config/new_preader"
    return os.path.join(os.path.expanduser(config_dir), "backups", "files")


@dataclass(frozen=True)
class FileBackup:
    """单文件覆盖前快照。"""

    original_path: str
    backup_path: str
    sha256: str
    size: int

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def backup_from_dict(data: Any) -> Optional[FileBackup]:
    """从 JSON 还原备份记录（纯函数），格式非法时返回 ``None``。"""
    if not isinstance(data, dict):
        return None
    try:
        return FileBackup(
            original_path=str(data["original_path"]),
            backup_path=str(data["backup_path"]),
            sha256=str(data.get("sha256") or ""),
            size=int(data.get("size") or 0),
        )
    except (KeyError, TypeError, ValueError):
        return None


@dataclass
class SnapshotReport:
    """一次快照的结果：成功项、缺失项与错误项。"""

    operation_id: str
    backups: List[FileBackup] = field(default_factory=list)
    missing: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "backups": [item.to_dict() for item in self.backups],
            "missing": list(self.missing),
            "errors": list(self.errors),
        }


def empty_restore_report() -> Dict[str, Any]:
    """统一的逐项恢复报告骨架（纯函数，避免各调用方自造协议）。"""
    return {"ok": 0, "failed": 0, "restored": [], "errors": []}


class FileSnapshotService:
    """文件覆盖快照与恢复；``backup_root`` 由构造函数注入（A3）。"""

    def __init__(self, backup_root: Optional[str] = None):
        self._backup_root = os.path.abspath(
            os.path.expanduser(backup_root or default_backup_root())
        )

    @property
    def backup_root(self) -> str:
        return self._backup_root

    def snapshot(self, paths: Sequence[str], operation_id: str) -> SnapshotReport:
        """覆盖前备份一组文件，返回逐项结果。"""
        report = SnapshotReport(operation_id=operation_id)
        target_dir = os.path.join(self._backup_root, operation_id)
        if paths:
            FileUtils.ensure_dir_exists(target_dir)
        for index, raw_path in enumerate(paths):
            original = os.path.abspath(os.path.expanduser(str(raw_path)))
            if not os.path.isfile(original):
                report.missing.append(original)
                continue
            try:
                digest = FileUtils.calculate_file_sha256(original)
                backup_path = os.path.join(
                    target_dir, f"{index:04d}_{os.path.basename(original)}"
                )
                if not FileUtils.copy_file(original, backup_path, overwrite=True):
                    raise OSError("复制原文件失败")
                report.backups.append(
                    FileBackup(
                        original_path=original,
                        backup_path=backup_path,
                        sha256=digest,
                        size=os.path.getsize(original),
                    )
                )
            except Exception as exc:
                logger.error(f"文件覆盖快照失败 {original}: {exc}")
                report.errors.append(f"{original}: {exc}")
        return report

    def restore(self, backups: Sequence[Any]) -> Dict[str, Any]:
        """逐项写回备份并校验 SHA256；失败项进入 ``errors``，不静默跳过。"""
        report = empty_restore_report()
        for raw in backups:
            backup = raw if isinstance(raw, FileBackup) else backup_from_dict(raw)
            if backup is None:
                report["failed"] += 1
                report["errors"].append("备份记录格式非法")
                continue
            if not os.path.isfile(backup.backup_path):
                report["failed"] += 1
                report["errors"].append(f"备份文件缺失: {backup.backup_path}")
                continue
            try:
                FileUtils.ensure_dir_exists(
                    os.path.dirname(backup.original_path) or "."
                )
                if not FileUtils.copy_file(
                    backup.backup_path, backup.original_path, overwrite=True
                ):
                    raise OSError("写回文件失败")
                digest = FileUtils.calculate_file_sha256(backup.original_path)
                if digest != backup.sha256:
                    raise OSError(f"哈希不一致: {digest} != {backup.sha256}")
                report["ok"] += 1
                report["restored"].append(backup.original_path)
            except Exception as exc:
                logger.error(f"文件覆盖快照恢复失败 {backup.original_path}: {exc}")
                report["failed"] += 1
                report["errors"].append(f"{backup.original_path}: {exc}")
        return report
