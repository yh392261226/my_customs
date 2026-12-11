"""统一缓存能力（N2 / P2.29）。

淘汰算法与 TTL **复用** ``src/utils/cache_manager.py`` 的 ``LRUCache``，
本模块只提供 N3–N6 约定的 ``TTLLRUCache(max_size, ttl_seconds)`` 接口，
以及纯函数 ``make_cache_key(*parts)``，避免各页面手写字典缓存与 key 字符串。
"""

from __future__ import annotations

import hashlib
import json
from enum import Enum
from typing import Any, Optional

from src.utils.cache_manager import LRUCache


def _normalize(value: Any) -> Any:
    """把任意值归一为可稳定序列化的结构（纯函数）。"""
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(k): _normalize(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_normalize(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def make_cache_key(*parts: Any) -> str:
    """由任意参数构造稳定缓存 key（纯函数，无副作用）。"""
    normalized = [_normalize(part) for part in parts]
    payload = json.dumps(normalized, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class TTLLRUCache:
    """带 TTL 的 LRU 缓存薄适配；底层复用 ``LRUCache`` 的淘汰实现。

    不缓存 ``None``（``get`` 以 ``None`` 表示未命中/已过期），与 ``dict.get`` 语义一致。
    """

    def __init__(self, max_size: int = 256, ttl_seconds: float = 300.0):
        self._max_size = max(1, int(max_size))
        self._ttl_seconds = float(ttl_seconds)
        self._cache = LRUCache(max_items=self._max_size)

    @property
    def max_size(self) -> int:
        return self._max_size

    @property
    def ttl_seconds(self) -> float:
        return self._ttl_seconds

    def get(self, key: str, default: Any = None) -> Any:
        value = self._cache.get(key)
        return default if value is None else value

    def set(self, key: str, value: Any, ttl_seconds: Optional[float] = None) -> None:
        self._cache.set(
            key,
            value,
            ttl_seconds=self._ttl_seconds if ttl_seconds is None else float(ttl_seconds),
        )

    def clear(self) -> None:
        self._cache.clear()

    def __contains__(self, key: str) -> bool:
        return self.get(key) is not None

    def __len__(self) -> int:
        stats = self._cache.get_stats()
        return int(stats.get("item_count", stats.get("size", 0)))
