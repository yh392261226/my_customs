"""统一错误码与爬取重试策略（N2 / P2.28 / P3.13 / P3.14）。

把散落在 ``TaskService``、UI notify 与 ``crawl_history.error_code`` 中的
裸字符串错误码收敛为枚举，并集中提供可读文案、爬取失败分类与「是否可重试」判定。
不重写 ``TaskError`` / ``TaskStatus``，只作为它们的单一取值来源。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Optional, Tuple


class ErrorCode(str, Enum):
    # 通用任务错误码（P2.28）
    UNKNOWN = "UNKNOWN"
    INTERRUPTED = "INTERRUPTED"
    WORKER_MISSING = "WORKER_MISSING"
    UNEXPECTED = "UNEXPECTED"
    E_PARSE = "E_PARSE"
    E_IO = "E_IO"
    E_NETWORK = "E_NETWORK"
    E_CANCELLED = "E_CANCELLED"
    E_VALIDATION = "E_VALIDATION"

    # 爬取失败领域错误码（P3.13）
    NETWORK_TIMEOUT = "NETWORK_TIMEOUT"
    HTTP_4XX = "HTTP_4XX"
    HTTP_5XX = "HTTP_5XX"
    PARSE_EMPTY = "PARSE_EMPTY"
    CHAPTER_MISSING = "CHAPTER_MISSING"
    SITE_DISABLED = "SITE_DISABLED"

    # 规则执行领域码（P3.19）：属于列表页规则求值，不是 crawl_history 的
    # 爬取失败分类，因此保持 CRAWL_ERROR_CODES 的 P3.13 六码集合不变。
    RULE_TIMEOUT = "RULE_TIMEOUT"


CRAWL_ERROR_CODES = frozenset(
    {
        ErrorCode.NETWORK_TIMEOUT,
        ErrorCode.HTTP_4XX,
        ErrorCode.HTTP_5XX,
        ErrorCode.PARSE_EMPTY,
        ErrorCode.CHAPTER_MISSING,
        ErrorCode.SITE_DISABLED,
    }
)

# 与站点管理页「正常即启用」的既有判定保持一致。
ACTIVE_SITE_STATUSES = frozenset(
    {"正常", "normal", "active", "enabled", "ok", "true", "1"}
)

RETRYABLE_CODES = frozenset(
    {
        ErrorCode.E_PARSE,
        ErrorCode.E_IO,
        ErrorCode.E_NETWORK,
        ErrorCode.NETWORK_TIMEOUT,
        ErrorCode.HTTP_5XX,
        ErrorCode.PARSE_EMPTY,
        ErrorCode.CHAPTER_MISSING,
    }
)

_DESCRIPTIONS = {
    ErrorCode.UNKNOWN: "未知错误",
    ErrorCode.INTERRUPTED: "进程中断，任务未完成",
    ErrorCode.WORKER_MISSING: "任务执行器缺失，无法重跑",
    ErrorCode.UNEXPECTED: "未预期的异常",
    ErrorCode.E_PARSE: "解析失败",
    ErrorCode.E_IO: "文件读写失败",
    ErrorCode.E_NETWORK: "网络请求失败",
    ErrorCode.E_CANCELLED: "操作已取消",
    ErrorCode.E_VALIDATION: "参数校验失败",
    ErrorCode.NETWORK_TIMEOUT: "网络请求超时",
    ErrorCode.HTTP_4XX: "HTTP 4xx 客户端错误",
    ErrorCode.HTTP_5XX: "HTTP 5xx 服务端错误",
    ErrorCode.PARSE_EMPTY: "解析结果为空",
    ErrorCode.CHAPTER_MISSING: "章节缺失",
    ErrorCode.SITE_DISABLED: "站点已禁用或异常",
    ErrorCode.RULE_TIMEOUT: "规则执行超时",
}

# 分类规则表：按优先级从上到下匹配；新增规则只改这一张表（单一真源）。
_CRAWL_TEXT_RULES: Tuple[Tuple[ErrorCode, Tuple[str, ...]], ...] = (
    (
        ErrorCode.SITE_DISABLED,
        (
            "site_disabled", "site disabled", "site is disabled",
            "站点已禁用", "站点异常", "站点不可用", "站点已关闭",
            "网站已禁用", "网站已关闭", "网站不可用",
        ),
    ),
    (
        ErrorCode.NETWORK_TIMEOUT,
        (
            "timeout", "timed out", "timeouterror", "readtimeout",
            "connecttimeout", "sockettimeout", "超时",
        ),
    ),
    (
        ErrorCode.CHAPTER_MISSING,
        (
            "chapter_missing", "chapter missing", "chapter not found",
            "no chapters", "章节缺失", "缺少章节", "未找到章节",
            "无章节", "章节列表为空", "章节为空",
        ),
    ),
    (
        ErrorCode.PARSE_EMPTY,
        (
            "parse_empty", "parse empty", "empty content", "no content",
            "parse failed", "解析为空", "解析结果为空", "解析失败",
            "内容为空", "空内容", "未解析到",
        ),
    ),
)

_HTTP_CODE_RE = re.compile(r"(?<!\d)([45]\d{2})(?!\d)")
_HTTP_CONTEXT_RE = re.compile(
    r"http|status|code|响应|状态码|请求|server error|client error",
    re.IGNORECASE,
)


def normalize_error_code(value: Any) -> ErrorCode:
    """把裸字符串/枚举/空值归一为 ``ErrorCode``（纯函数）。"""
    if isinstance(value, ErrorCode):
        return value
    if isinstance(value, str):
        try:
            return ErrorCode(value)
        except ValueError:
            return ErrorCode.UNKNOWN
    return ErrorCode.UNKNOWN


def describe(code: Any) -> str:
    """返回错误码的可读文案（纯函数）。"""
    return _DESCRIPTIONS.get(normalize_error_code(code), _DESCRIPTIONS[ErrorCode.UNKNOWN])


def is_retryable(code: Any) -> bool:
    """判断错误是否允许重试（纯函数）。"""
    return normalize_error_code(code) in RETRYABLE_CODES


def is_site_disabled(site_status: Any) -> bool:
    """站点是否处于禁用/异常状态（纯函数）；空值视为未标注，不拦截。"""
    normalized = str(site_status or "").strip().lower()
    return bool(normalized) and normalized not in ACTIVE_SITE_STATUSES


def _error_parts(error: Any) -> Tuple[str, Optional[int]]:
    """从异常 / 结果字典 / 字符串中提取可分类文本与 HTTP 状态码（纯函数）。"""
    if error is None:
        return "", None
    if isinstance(error, BaseException):
        response = getattr(error, "response", None)
        status = getattr(response, "status_code", None)
        return f"{type(error).__name__}: {error}", status if isinstance(status, int) else None
    if isinstance(error, dict):
        message = str(
            error.get("error_message") or error.get("message") or error.get("error") or ""
        )
        raw = error.get("status_code") or error.get("http_status")
        return message, raw if isinstance(raw, int) and not isinstance(raw, bool) else None
    if isinstance(error, ErrorCode):
        return error.value, None
    return str(error), None


def classify_crawl_error(
    error: Any = None,
    *,
    error_message: str = "",
    status_code: Optional[int] = None,
    site_status: str = "",
) -> ErrorCode:
    """把一次爬取失败归类到领域错误码（纯函数，无 IO）。

    ``error`` 可为异常对象、解析器结果字典或裸字符串；优先使用显式
    ``site_status`` / ``status_code``，再按文本规则表匹配，最后回退
    ``UNKNOWN``（仍保证错误码非空）。
    """
    if is_site_disabled(site_status):
        return ErrorCode.SITE_DISABLED

    detail, inferred_code = _error_parts(error)
    haystack = " ".join(part for part in (error_message, detail) if part).lower()

    code = status_code if status_code is not None else inferred_code
    if isinstance(code, int) and not isinstance(code, bool):
        if 400 <= code < 500:
            return ErrorCode.HTTP_4XX
        if 500 <= code < 600:
            return ErrorCode.HTTP_5XX

    for candidate, keywords in _CRAWL_TEXT_RULES:
        if any(keyword in haystack for keyword in keywords):
            return candidate

    match = _HTTP_CODE_RE.search(haystack)
    if match and _HTTP_CONTEXT_RE.search(haystack):
        return ErrorCode.HTTP_4XX if match.group(1).startswith("4") else ErrorCode.HTTP_5XX

    return ErrorCode.UNKNOWN


def resolve_failure_error_code(
    error_code: Any = None,
    *,
    error: Any = None,
    error_message: str = "",
    status_code: Optional[int] = None,
    site_status: str = "",
    fallback: Any = ErrorCode.UNKNOWN,
) -> str:
    """收敛失败记录的错误码，保证返回非空规范字符串（纯函数、单一真源）。

    调用方显式给定的合法码优先；否则由 ``classify_crawl_error`` 分类；
    仍无法识别时使用 ``fallback``。DB 层用它兜底，避免各写入点各写一套判断。
    """
    if error_code not in (None, ""):
        candidate = normalize_error_code(error_code)
        if candidate is not ErrorCode.UNKNOWN:
            return candidate.value
    classified = classify_crawl_error(
        error,
        error_message=error_message,
        status_code=status_code,
        site_status=site_status,
    )
    if classified is ErrorCode.UNKNOWN:
        return normalize_error_code(fallback).value
    return classified.value


class CrawlErrorClassifier:
    """爬取失败分类器（可注入的规则对象，包装一组纯函数）。

    DB 层与爬取管理器共用同一个默认实例；替换规则时只需注入新实例，
    不必改动任何失败写入点。
    """

    def __init__(self, *, fallback: ErrorCode = ErrorCode.UNKNOWN):
        self.fallback = fallback

    @staticmethod
    def is_site_disabled(site_status: Any) -> bool:
        return is_site_disabled(site_status)

    def classify(self, error: Any = None, **kwargs: Any) -> ErrorCode:
        return classify_crawl_error(error, **kwargs)

    def resolve(self, error_code: Any = None, **kwargs: Any) -> str:
        kwargs.setdefault("fallback", self.fallback)
        return resolve_failure_error_code(error_code, **kwargs)


DEFAULT_CRAWL_ERROR_CLASSIFIER = CrawlErrorClassifier()


# ---------------------------------------------------------------------------
# P3.14：爬取失败的指数退避策略（纯计算，可注入）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RetryPolicy:
    """不可变的重试策略值对象；所有计算均为纯函数且时钟可注入。"""

    base_seconds: float = 300.0
    max_attempts: int = 3
    cap_seconds: float = 86400.0

    def delay_seconds(self, attempt: int) -> float:
        """第 ``attempt`` 次失败后的退避秒数 ``base * 2^(attempt-1)``，按上限封顶。"""
        if attempt < 1:
            return 0.0
        exponent = min(attempt - 1, 32)
        return min(self.base_seconds * (2 ** exponent), self.cap_seconds)

    def next_retry_at(self, attempt: int, *, now: Optional[datetime] = None) -> str:
        """计算下次可重试时间（ISO 8601 字符串）。"""
        return ((now or datetime.now()) + timedelta(seconds=self.delay_seconds(attempt))).isoformat()

    def should_retry(self, attempt: int, next_retry_at: Any = "", *, now: Optional[datetime] = None) -> bool:
        """是否允许再次尝试：未达次数上限且已到退避时间。"""
        return attempt < self.max_attempts and is_retry_due(next_retry_at, now=now)


DEFAULT_RETRY_POLICY = RetryPolicy()


def parse_retry_time(value: Any) -> Optional[datetime]:
    """把 ISO 时间字符串解析为 datetime；空值/非法值返回 ``None``（纯函数）。"""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def is_retry_due(next_retry_at: Any, *, now: Optional[datetime] = None) -> bool:
    """是否到达重试时间；空值或非法时间视为立即可重试（纯函数）。"""
    due = parse_retry_time(next_retry_at)
    return due is None or (now or datetime.now()) >= due


def retry_policy_from_config(config: Any) -> RetryPolicy:
    """从配置字典构造 ``RetryPolicy``（纯函数，缺项/非法值回退默认）。"""
    section = config.get("crawler", {}) if isinstance(config, dict) else {}
    if not isinstance(section, dict):
        section = {}

    def positive(raw: Any, fallback: Any, cast: Any) -> Any:
        try:
            value = cast(raw)
        except (TypeError, ValueError):
            return fallback
        return value if value > 0 else fallback

    defaults = DEFAULT_RETRY_POLICY
    return RetryPolicy(
        base_seconds=float(positive(section.get("retry_base_seconds"), defaults.base_seconds, float)),
        max_attempts=int(positive(section.get("retry_max_attempts"), defaults.max_attempts, int)),
        cap_seconds=float(positive(section.get("retry_cap_seconds"), defaults.cap_seconds, float)),
    )
