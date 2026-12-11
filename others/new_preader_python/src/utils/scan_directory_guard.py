"""
P6.2：``/scan_directory`` 目录白名单（纯输入校验，不改变鉴权机制）。

只允许扫描 ``paths.library`` 与 ``advanced.book_directories`` 配置下的目录；
``browser_server.api_enabled=false`` 时整个接口禁用。路径先展开 ``~`` / 环境变量
再 ``realpath``，因此书库目录内指向外部（如 ``/Users``）的符号链接也会被拒绝。

对外入口：
  - 纯函数：``normalize_directory`` / ``configured_scan_roots`` / ``is_within``
  - ``ScanDirectoryVerdict``：不可变判定结果
  - ``validate_scan_directory`` / ``scan_directory_enabled``：白名单与开关判定
  - ``guard_scan_request``：供 HTTP 处理层使用的单一入口
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Tuple


@dataclass(frozen=True)
class ScanDirectoryVerdict:
    """目录校验结果；``root`` 为命中的白名单根目录。"""

    allowed: bool
    reason: str = ""
    directory: str = ""
    root: str = ""


def normalize_directory(value: Any) -> str:
    """展开 ``~`` / 环境变量、转绝对路径并解析符号链接；空值返回空串。"""
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        return os.path.realpath(os.path.expanduser(os.path.expandvars(raw)))
    except (OSError, ValueError, TypeError):
        return ""


def configured_scan_roots(config: Optional[Mapping[str, Any]]) -> Tuple[str, ...]:
    """从 ``paths.library`` + ``advanced.book_directories`` 收集去重后的白名单根。"""
    cfg = config or {}
    paths = cfg.get("paths") or {}
    advanced = cfg.get("advanced") or {}
    raw: list = [paths.get("library")]
    extras = advanced.get("book_directories") or []
    if isinstance(extras, str):
        extras = [part.strip() for part in extras.split(",")]
    elif not isinstance(extras, (list, tuple, set)):
        extras = []
    raw.extend(extras)
    return tuple(root for root in dict.fromkeys(normalize_directory(item) for item in raw) if root)


def is_within(path: str, root: str) -> bool:
    """``path`` 是否等于或在 ``root`` 之下；路径必须已经规范化。"""
    if not path or not root:
        return False
    try:
        return os.path.commonpath([path, root]) == root
    except (ValueError, OSError):
        return False


def validate_scan_directory(directory: Any,
                            config: Optional[Mapping[str, Any]]) -> ScanDirectoryVerdict:
    """校验待扫描目录；不在白名单内时给出可回显给客户端的原因。"""
    target = normalize_directory(directory)
    if not target:
        return ScanDirectoryVerdict(False, "无效的目录路径")
    roots = configured_scan_roots(config)
    if not roots:
        return ScanDirectoryVerdict(False, "未配置允许的书库目录")
    for root in roots:
        if is_within(target, root):
            return ScanDirectoryVerdict(True, "", target, root)
    return ScanDirectoryVerdict(False, "目录不在允许的书库目录范围内")


def scan_directory_enabled(config: Optional[Mapping[str, Any]]) -> bool:
    """``browser_server.api_enabled=false`` 时禁用该接口（默认启用）。"""
    browser_cfg = (config or {}).get("browser_server") or {}
    return bool(browser_cfg.get("api_enabled", True))


def get_scan_config() -> Mapping[str, Any]:
    """每次请求读取当前配置，设置中心改书库目录或开关后无需重启服务。"""
    try:
        from src.config.config_manager import ConfigManager
        return ConfigManager.get_instance().get_config() or {}
    except Exception:
        try:
            from src.config.default_config import DEFAULT_CONFIG
            return DEFAULT_CONFIG
        except Exception:
            return {}


def guard_scan_request(directory: Any,
                       config: Optional[Mapping[str, Any]] = None
                       ) -> Tuple[int, str, ScanDirectoryVerdict]:
    """HTTP 层单一入口：返回 ``(status, error, verdict)``；``status=0`` 表示放行。"""
    cfg = config if config is not None else get_scan_config()
    if not scan_directory_enabled(cfg):
        return 403, "接口已禁用（api_enabled=false）", ScanDirectoryVerdict(False, "接口已禁用")
    verdict = validate_scan_directory(directory, cfg)
    if not verdict.allowed:
        return 400, verdict.reason, verdict
    return 0, "", verdict
