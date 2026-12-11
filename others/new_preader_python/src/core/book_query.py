"""书库统一查询（N5 / P5.1）。

把书架页原先散落在 UI 中的「多关键词解析 → 简繁/大小写归一化 → 字段匹配 →
格式/作者筛选 → 排序」收敛为纯函数，供 ``Bookshelf.search_books()`` 与书架页共用，
避免 DB 检索与内存筛选出现两套语义。``filters`` 直接沿用 P2.23
``FilterBar.get_filters()`` 的 ``Dict[str, str]`` 结构。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from src.core.book import normalize_reading_status
from src.utils.book_title_utils import normalize_search_keyword
from src.utils.string_utils import normalize_match_text

TOKEN_SPLIT_RE = re.compile(r"[\s.\-—－~～_·、]+")
MATCH_FIELDS: Tuple[str, ...] = ("title", "author", "pinyin", "tags")
SORTABLE_FIELDS = frozenset(
    {"title", "author", "format", "pinyin", "add_date", "size", "file_size",
     "series", "series_index", "reading_status"}
)
IGNORED_FILTER_VALUES = frozenset({"", "all", "none"})


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _filter_value(filters: Mapping[str, str], *keys: str) -> str:
    """取第一个有效筛选值；``all`` / 空值视为未设置。"""
    for key in keys:
        value = _text(filters.get(key, "")).strip()
        if value and value.lower() not in IGNORED_FILTER_VALUES:
            return value
    return ""


@dataclass(frozen=True)
class BookSearchSpec:
    """一次书库查询的完整描述；``signature`` 可直接参与 ``make_cache_key``。"""

    query: str = ""
    sort: str = ""
    filters: Mapping[str, str] = field(default_factory=dict)
    user_id: Optional[int] = None

    @classmethod
    def from_filters(
        cls,
        filters: Optional[Mapping[str, Any]],
        *,
        query: Optional[str] = None,
        sort: Optional[str] = None,
        user_id: Optional[int] = None,
    ) -> "BookSearchSpec":
        values: Dict[str, str] = {
            str(key): _text(value) for key, value in dict(filters or {}).items()
        }
        return cls(
            query=_text(query if query is not None else values.get("keyword", "")),
            sort=_text(sort),
            filters=values,
            user_id=user_id,
        )

    @property
    def effective_query(self) -> str:
        return self.query or _text(self.filters.get("keyword", ""))

    @property
    def normalized_query(self) -> str:
        return normalize_match_text(self.effective_query)

    @property
    def filter_signature(self) -> str:
        return "; ".join(
            f"{key}={value}" for key, value in sorted(self.filters.items()) if value
        )

    @property
    def signature(self) -> str:
        """稳定查询签名（P5.3 缓存 key 的输入之一）。"""
        return "|".join(
            (self.normalized_query, self.sort, self.filter_signature, _text(self.user_id))
        )


def parse_search_query(query: str) -> Tuple[List[str], str]:
    """解析查询串：``+`` 为 AND、逗号为 OR，并按书名连接符拆词元后归一化。"""
    raw = _text(query).strip()
    if not raw:
        return [], "or"
    logic = "and" if "+" in raw else "or"
    parts = raw.split("+") if logic == "and" else raw.split(",")
    tokens: List[str] = []
    for part in parts:
        for token in TOKEN_SPLIT_RE.split(part):
            token = token.strip()
            if not token:
                continue
            normalized = normalize_search_keyword(token) or token.lower()
            normalized = normalize_match_text(normalized)
            if normalized:
                tokens.append(normalized)
    return tokens, logic


def book_matches_query(book: Any, tokens: Sequence[str], logic: str = "or") -> bool:
    """与旧书架页内存筛选同语义：词元命中标题/作者/拼音/标签任一字段。"""
    if not tokens:
        return True
    fields = tuple(
        normalize_match_text(_text(getattr(book, name, ""))) for name in MATCH_FIELDS
    )
    hits = [any(token in value for value in fields) for token in tokens]
    return all(hits) if logic == "and" else any(hits)


def tag_names_from_text(tags: Any) -> Tuple[str, ...]:
    """P5.9 把 `books.tags` 展示缓存（或名称序列）归一为标签名元组。

    `tags=None` 返回空元组；中英文逗号统一，逐项去空白并做简繁/大小写归一化。
    """
    if tags is None:
        return ()
    if isinstance(tags, str):
        parts = tags.replace("，", ",").split(",")
    else:
        parts = [str(item).replace("，", ",") for item in tags]
    return tuple(
        normalize_match_text(piece.strip())
        for item in parts
        for piece in item.split(",")
        if piece.strip()
    )


def book_matches_tag_exact(book: Any, tag: str) -> bool:
    """P5.9 精确标签匹配：「玄幻」不命中「玄幻修仙」，`tags=None` 不抛异常。"""
    wanted = normalize_match_text(str(tag or "").strip().replace("，", ","))
    if not wanted:
        return False
    return wanted in tag_names_from_text(getattr(book, "tags", None))


def book_matches_filters(book: Any, filters: Mapping[str, str]) -> bool:
    """格式 / 作者 / 标签 / 分类 / 阅读状态 / 丛书筛选；``tags=None`` 按空串处理，不抛异常。"""
    fmt = _filter_value(filters, "format", "file_format")
    if fmt and fmt.lstrip(".").lower() != _text(
        getattr(book, "format", "")
    ).lstrip(".").lower():
        return False
    author = _filter_value(filters, "author")
    if author and normalize_match_text(author) != normalize_match_text(
        _text(getattr(book, "author", ""))
    ):
        return False
    tag = _filter_value(filters, "tag")
    if tag and not book_matches_tag_exact(book, tag):
        return False
    category = _filter_value(filters, "category")
    if category:
        categories = getattr(book, "categories", None) or []
        haystack = normalize_match_text(" ".join(_text(item) for item in categories))
        if normalize_match_text(category) not in haystack:
            return False
    # P5.14：阅读状态与丛书筛选，复用模型层归一化纯函数，
    # 使 FilterBar / 智能书单 / DB 精筛 / UI 后置条件用同一口径。
    status = _filter_value(filters, "reading_status")
    if status and normalize_reading_status(status) != normalize_reading_status(
        getattr(book, "reading_status", "")
    ):
        return False
    series = _filter_value(filters, "series")
    if series and normalize_match_text(series) != normalize_match_text(
        _text(getattr(book, "series", ""))
    ):
        return False
    return True


def series_group_key(book: Any) -> Tuple[str, float]:
    """P5.14 丛书分组的复合排序键（纯函数）：丛书名 + 丛书内序号。

    无丛书的书统一归到空串组，排在有丛书分组之前；序号非法值由
    ``normalize_series_index`` 兜底为 0。
    """
    from src.core.book import normalize_series_index

    return (
        normalize_match_text(_text(getattr(book, "series", ""))),
        normalize_series_index(getattr(book, "series_index", 0)),
    )


def group_books_by_series(books: Sequence[Any]) -> List[Tuple[str, List[Any]]]:
    """P5.14 按丛书分组（纯函数），组内按序号排序，返回 ``(丛书名, 书籍列表)``。"""
    groups: Dict[str, List[Any]] = {}
    for book in books:
        groups.setdefault(series_group_key(book)[0], []).append(book)
    return [
        (name, sorted(members, key=series_group_key))
        for name, members in sorted(groups.items(), key=lambda item: item[0])
    ]


def sort_books_by_key(books: Sequence[Any], sort: str) -> List[Any]:
    """``sort`` 支持 ``field`` / ``-field`` / ``+field``；未知键保持原顺序。"""
    key = _text(sort).strip()
    if not key:
        return list(books)
    reverse = key.startswith("-")
    name = key.lstrip("+-")
    if name not in SORTABLE_FIELDS:
        return list(books)

    def sort_key(book: Any) -> Tuple[int, Any]:
        value = getattr(book, name, "")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return (0, value)
        return (1, normalize_match_text(_text(value)))

    return sorted(books, key=sort_key, reverse=reverse)


def filter_books(books: Sequence[Any], spec: BookSearchSpec) -> List[Any]:
    """按统一 spec 完成精筛与排序（纯函数，无副作用）。"""
    if not isinstance(spec, BookSearchSpec):
        spec = BookSearchSpec.from_filters(spec)
    tokens, logic = parse_search_query(spec.effective_query)
    selected = [
        book
        for book in books
        if book_matches_filters(book, spec.filters)
        and book_matches_query(book, tokens, logic)
    ]
    return sort_books_by_key(selected, spec.sort)
