"""
P6.1：浏览器阅读器 / API 的统一请求来源白名单（仅做输入防护）。

不参与 ``api_secret`` 的生成与校验，不改变开放模式语义（X1/X2 明确排除），
也不新增鉴权机制：只判断 ``Origin`` / ``Host`` 是否属于本机、回环、当前局域网
地址或配置的可信来源，并让所有响应只回显白名单内的 Origin，不再使用 ``*``。

对外入口：
  - 纯函数：``normalize_host`` / ``split_host_header`` / ``normalize_origin``
  - ``OriginPolicy``：不可变策略对象（A7 / A4：判定逻辑单一真源）
  - ``default_origin_policy`` / ``get_origin_policy``：从配置构造策略
  - ``apply_cors_headers``：所有历史 ``send_header(ACAO, '*')`` 的统一替代
  - ``guard_request_source``：入口处拒绝陌生 Origin / Host
"""

from __future__ import annotations

import socket
import time
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional, Tuple
from urllib.parse import urlsplit

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})
ALLOWED_ORIGIN_SCHEMES = frozenset({"http", "https"})


def normalize_host(value: Any) -> str:
    """把主机名/IP 规整为小写、无端口、无方括号、无尾点；空输入返回空串。"""
    raw = str(value or "").strip().lower()
    if not raw:
        return ""
    if raw.startswith("[") and "]" in raw:
        raw = raw[1:raw.index("]")]
    elif raw.count(":") == 1:
        raw = raw.split(":", 1)[0]
    return raw.rstrip(".")


def split_host_header(value: Any) -> Tuple[str, str]:
    """把 ``Host`` 头拆成 ``(host, port)``；兼容 ``[::1]:54321``。"""
    raw = str(value or "").strip()
    if not raw:
        return "", ""
    if raw.startswith("["):
        end = raw.find("]")
        if end >= 0:
            rest = raw[end + 1:]
            return normalize_host(raw[1:end]), (rest[1:] if rest.startswith(":") else "")
    if raw.count(":") == 1:
        host, port = raw.rsplit(":", 1)
        return normalize_host(host), port
    return normalize_host(raw), ""


def normalize_origin(value: Any) -> str:
    """规范化 ``Origin`` 头；``null`` 原样保留，非法值返回空串。"""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if raw.lower() == "null":
        return "null"
    try:
        parts = urlsplit(raw)
        if parts.scheme.lower() not in ALLOWED_ORIGIN_SCHEMES or not parts.hostname:
            return ""
        host = normalize_host(parts.hostname)
        port = parts.port
    except (ValueError, TypeError):
        return ""
    host_part = f"[{host}]" if ":" in host else host
    return f"{parts.scheme.lower()}://{host_part}{':' + str(port) if port else ''}"


def local_host_candidates() -> frozenset:
    """回环地址 + 本机主机名（含 .local 形式），不触发网络 IO。"""
    hosts = set(LOOPBACK_HOSTS)
    try:
        name = normalize_host(socket.gethostname())
        if name:
            hosts.add(name)
            if not name.endswith(".local"):
                hosts.add(f"{name}.local")
    except Exception:
        pass
    return frozenset(hosts)


_LAN_IP_CACHE: Tuple[float, str] = (0.0, "")
_LAN_IP_TTL_SECONDS = 60.0


def current_lan_ip() -> str:
    """复用浏览器服务已有的局域网 IP 探测，带 60 秒缓存避免每请求探网。"""
    global _LAN_IP_CACHE
    now = time.monotonic()
    ts, cached = _LAN_IP_CACHE
    if ts and now - ts < _LAN_IP_TTL_SECONDS:
        return cached
    ip = ""
    try:
        from src.utils.browser_reader_server_manager import get_lan_ip
        ip = str(get_lan_ip() or "").strip()
    except Exception:
        ip = ""
    _LAN_IP_CACHE = (now, ip)
    return ip


@dataclass(frozen=True)
class OriginPolicy:
    """来源白名单策略；判定与回显都由这一个不可变对象负责。"""

    hosts: frozenset = frozenset()
    trusted_origins: frozenset = frozenset()
    allow_file_origin: bool = True
    enforce_host: bool = True

    def origin_allowed(self, origin: Optional[str]) -> bool:
        norm = normalize_origin(origin)
        if not norm:
            return False
        if norm == "null":
            return self.allow_file_origin
        if norm in self.trusted_origins:
            return True
        try:
            return normalize_host(urlsplit(norm).hostname) in self.hosts
        except (ValueError, TypeError):
            return False

    def echo_origin(self, origin: Optional[str]) -> Optional[str]:
        """返回可安全回显的规范化 Origin；不允许时返回 ``None``。"""
        norm = normalize_origin(origin)
        return norm if norm and self.origin_allowed(norm) else None

    def host_allowed(self, host_header: Optional[str]) -> bool:
        if not self.enforce_host:
            return True
        raw = str(host_header or "").strip()
        if not raw:
            return True
        host, _port = split_host_header(raw)
        return bool(host) and host in self.hosts


def default_origin_policy(config: Optional[Mapping[str, Any]] = None, *,
                          lan_ip: Optional[str] = None) -> OriginPolicy:
    """由 ``browser_server`` 配置构造策略；可信 Origin 的主机自动并入 Host 白名单。"""
    browser_cfg = (config or {}).get("browser_server") or {}
    hosts = set(local_host_candidates())
    hosts.add(normalize_host(browser_cfg.get("host")))
    hosts.add(normalize_host(lan_ip if lan_ip is not None else current_lan_ip()))

    raw_trusted = browser_cfg.get("trusted_origins") or []
    if isinstance(raw_trusted, str):
        raw_trusted = [part.strip() for part in raw_trusted.split(",")]
    trusted = frozenset(
        item for item in (normalize_origin(value) for value in raw_trusted)
        if item and item != "null"
    )
    for item in trusted:
        try:
            hosts.add(normalize_host(urlsplit(item).hostname))
        except (ValueError, TypeError):
            pass
    return OriginPolicy(
        hosts=frozenset(host for host in hosts if host),
        trusted_origins=trusted,
        allow_file_origin=bool(browser_cfg.get("allow_file_origin", True)),
        enforce_host=bool(browser_cfg.get("enforce_host_whitelist", True)),
    )


def get_origin_policy() -> OriginPolicy:
    """每次请求读取当前配置，便于设置中心改可信来源后无需重启服务。"""
    try:
        from src.config.config_manager import ConfigManager
        cfg = ConfigManager.get_instance().get_config() or {}
    except Exception:
        cfg = {}
    return default_origin_policy(cfg)


def allowed_request_origin(headers: Any, *, policy: Optional[OriginPolicy] = None) -> Optional[str]:
    """从请求头取 Origin，返回可回显值；无 Origin 或不在白名单时返回 ``None``。"""
    raw = headers.get("Origin") if headers is not None else None
    if not raw:
        return None
    return (policy or get_origin_policy()).echo_origin(raw)


def apply_cors_headers(handler: Any, *, policy: Optional[OriginPolicy] = None) -> bool:
    """所有历史 ``send_header('Access-Control-Allow-Origin', '*')`` 的统一替代。

    同源/直接访问（无 Origin）不需要 CORS 头，因此不发送；
    陌生 Origin 不返回 CORS 头，浏览器会自行拦截跨源读取。
    """
    headers = getattr(handler, "headers", None)
    raw = headers.get("Origin") if headers is not None else None
    if not raw:
        return False
    origin = (policy or get_origin_policy()).echo_origin(raw)
    if not origin:
        return False
    handler.send_header("Access-Control-Allow-Origin", origin)
    handler.send_header("Vary", "Origin")
    return True


def _reject(handler: Any, status: int, message: str) -> None:
    import json
    payload = json.dumps({"success": False, "error": message}, ensure_ascii=False).encode("utf-8")
    try:
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(payload)))
        handler.end_headers()
        handler.wfile.write(payload)
    except Exception:
        pass


def guard_request_source(handler: Any, *, policy: Optional[OriginPolicy] = None) -> bool:
    """入口防护：陌生 Origin 返回 403、陌生 Host 返回 400；放行返回 True。

    只校验来源，不校验密钥；原 ``check_auth`` / ``_verify_request`` 保持不变。
    """
    active = policy or get_origin_policy()
    headers = getattr(handler, "headers", None)
    origin = headers.get("Origin") if headers is not None else None
    if origin and not active.origin_allowed(origin):
        _reject(handler, 403, "请求来源不在白名单")
        return False
    host = headers.get("Host") if headers is not None else None
    if host and not active.host_allowed(host):
        _reject(handler, 400, "请求 Host 不在白名单")
        return False
    return True
