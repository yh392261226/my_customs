"""可复用的 SQL 片段构建器。

把跨多个查询复用的 SQL 语义集中到类里，避免 ``DatabaseManager``
的不同方法复制同一段窗口函数 SQL；表结构也用声明式对象集中定义，
供建表、建索引与旧库补列共用。
"""

from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, ClassVar, Dict, Mapping, Optional, Tuple

from src.utils.book_title_utils import normalize_search_keyword
from src.utils.string_utils import normalize_match_text


@lru_cache(maxsize=32768)
def _crawl_match_norm(text: str) -> str:
    """SQLite ``CRAWL_MATCH_NORM`` 的实现：无标点搜索键（与关键词侧同口径）。

    沿用 ``normalize_match_text`` 的简繁/全半角/大小写归一化并去标点空白；
    额外去掉 ``_``，避免关键词里的下划线被 SQLite ``LIKE`` 当作通配符。
    按列值缓存，避免筛选逐字输入时每行重复计算。
    """
    return normalize_match_text(text, remove_punctuation=True).replace('_', '')


def register_crawl_history_match_functions(conn: Any) -> None:
    """给爬取历史分页连接注册 ``CRAWL_MATCH_NORM``，供 ``CrawlHistoryQuery`` 使用。"""
    conn.create_function(
        "CRAWL_MATCH_NORM", 1, _crawl_match_norm, deterministic=True
    )


def normalize_history_keyword(raw: Any) -> str:
    """把筛选/搜索关键词归一为与 ``CRAWL_MATCH_NORM`` 列值可比的纯文本键。

    先按旧智能搜索同口径用 ``normalize_search_keyword`` 剥书名号、章节号、
    作者与站点后缀，再统一简繁/全半角并去标点空白；这样无论用户输入带
    标点全名、无标点核心名还是带噪声的整条标题，都能命中同一本书。
    清洗后为空时回退到原词去标点。
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    cleaned = normalize_search_keyword(text) or text
    return _crawl_match_norm(cleaned)


def normalize_history_keyword_literal(raw: Any) -> str:
    """保留章节信息的字面归一形态，用于与 DB 列做精确子串匹配。

    DB 列 ``CRAWL_MATCH_NORM(novel_title)`` 保留章节号；当章节括号后还带
    「（父女）」「[原创]」「+番外」或无「作者」前缀的作者名时，剥掉章节的
    关键词会变成「书名+尾部标签」的中间缺段子串而漏召回。本形态只做
    简繁/全半角/标点空白/下划线归一，与剥章节形态取 OR 并集。
    """
    return _crawl_match_norm(str(raw or "").strip())


@dataclass(frozen=True)
class LatestReadingProgressQuery:
    """构建「每本书最新一条阅读进度」查询。

    Args:
        user_id: 指定用户时只取该用户的阅读历史；``None`` 表示不过滤用户。
        partition_by_user: 为 ``True`` 时按 ``book_path + user_id`` 分组，
            每个用户各取一条；为 ``False`` 时按 ``book_path`` 分组，
            适合非多用户/超级管理员视图。
    """

    user_id: Optional[int] = None
    partition_by_user: bool = True

    @property
    def params(self) -> Tuple[int, ...]:
        return () if self.user_id is None else (self.user_id,)

    def ranked_source_sql(self) -> str:
        partition = (
            "book_path, COALESCE(user_id, 0)"
            if self.partition_by_user
            else "book_path"
        )
        where_clause = (
            "WHERE user_id = ?" if self.user_id is not None else ""
        )
        return f"""
            SELECT
                book_path,
                read_date,
                reading_progress,
                total_pages,
                word_count,
                ROW_NUMBER() OVER (
                    PARTITION BY {partition}
                    ORDER BY read_date DESC, id DESC
                ) AS rn
            FROM reading_history
            {where_clause}
        """

    def latest_rows_sql(self) -> str:
        return f"""
            SELECT
                book_path,
                read_date AS last_read_date,
                reading_progress,
                total_pages,
                word_count
            FROM (
                {self.ranked_source_sql()}
            ) ranked
            WHERE rn = 1
        """

    def left_join_sql(self, alias: str = "rh", book_column: str = "b.path") -> str:
        return f"""
            LEFT JOIN (
                {self.latest_rows_sql()}
            ) {alias} ON {alias}.book_path = {book_column}
        """


@dataclass(frozen=True)
class ReadingHistoryFilter:
    """构建阅读历史的公共 ``WHERE`` 条件，供查询与删除复用。"""

    book_path: Optional[str] = None
    user_id: Optional[int] = None

    @property
    def params(self) -> Tuple[Any, ...]:
        params: list[Any] = []
        if self.book_path:
            params.append(self.book_path)
        if self.user_id is not None:
            params.append(self.user_id)
        return tuple(params)

    def where_clause(self) -> str:
        conditions = []
        if self.book_path:
            conditions.append("book_path = ?")
        if self.user_id is not None:
            conditions.append("user_id = ?")
        return " WHERE " + " AND ".join(conditions) if conditions else ""


@dataclass(frozen=True)
class ColumnSpec:
    """单列表定义。

    ``definition`` 同时用于 ``CREATE TABLE`` 与旧库 ``ALTER TABLE ADD COLUMN``，
    因此只放两处都合法的 SQL（类型、``DEFAULT``、``PRIMARY KEY`` 等）。
    """

    name: str
    definition: str


@dataclass(frozen=True)
class TableSchema:
    """声明式表结构：建表、建索引、旧库补列共用同一份定义。

    把表结构集中成数据而不是散落的 SQL 字符串，由 ``DatabaseManager``
    的 ``_apply_schema`` 统一执行，避免 DDL 与 ``PRAGMA table_info`` 校验各写一遍。

    Args:
        name: 表名。
        columns: 新表完整列定义。
        indexes: ``(索引名, 列表达式)`` 列表。
        legacy_columns: 需要为旧库补齐的列；新表一般为空。
    """

    name: str
    columns: Tuple[ColumnSpec, ...]
    indexes: Tuple[Tuple[str, str], ...] = ()
    legacy_columns: Tuple[ColumnSpec, ...] = ()

    @property
    def column_names(self) -> Tuple[str, ...]:
        return tuple(column.name for column in self.columns)

    def create_table_sql(self) -> str:
        body = ",\n    ".join(
            f"{column.name} {column.definition}" for column in self.columns
        )
        return f"CREATE TABLE IF NOT EXISTS {self.name} (\n    {body}\n)"

    def create_index_sqls(self) -> Tuple[str, ...]:
        return tuple(
            f"CREATE INDEX IF NOT EXISTS {index_name} ON {self.name}({column_expr})"
            for index_name, column_expr in self.indexes
        )

    def upsert_sql(
        self,
        conflict_columns: Tuple[str, ...],
        preserve_columns: Tuple[str, ...] = (),
    ) -> str:
        """生成按全列 UPSERT 的 SQL。

        ``conflict_columns`` 是冲突目标（一般是主键），``preserve_columns``
        是冲突时保持不变的列（如 ``created_at``）。参数顺序与
        ``column_names`` 一致，供各仓储的 ``to_params`` 复用。
        """
        columns = self.column_names
        placeholders = ", ".join("?" for _ in columns)
        skip = set(conflict_columns) | set(preserve_columns)
        update_columns = [name for name in columns if name not in skip]
        conflict_sql = ", ".join(conflict_columns)
        base = (
            f"INSERT INTO {self.name} ({', '.join(columns)}) "
            f"VALUES ({placeholders}) ON CONFLICT({conflict_sql})"
        )
        if not update_columns:
            return base + " DO NOTHING"
        set_clause = ", ".join(
            f"{name}=excluded.{name}" for name in update_columns
        )
        return base + f" DO UPDATE SET {set_clause}"


@dataclass(frozen=True)
class CrawlHistoryQuery:
    """爬取历史服务端分页的单一查询源（N3 / P3.1、P3.2）。

    ``filters`` 直接沿用 ``FilterBar.get_filters()`` 的字典结构；
    ``count_sql()`` 与 ``paged_sql()`` 共用 ``where_clause()`` / ``params``，
    保证「分页条数」与「总数」的筛选条件不会各自漂移。
    排序只接受白名单，避免把 UI 字符串直接拼进 ``ORDER BY``。
    """

    SORT_COLUMNS: ClassVar[Dict[str, str]] = {
        "time_desc": "crawl_time DESC, id DESC",
        "time_asc": "crawl_time ASC, id ASC",
        "title_asc": "novel_title COLLATE NOCASE ASC, id DESC",
        "title_desc": "novel_title COLLATE NOCASE DESC, id DESC",
        "status_asc": "status ASC, id DESC",
        "status_desc": "status DESC, id DESC",
    }
    DEFAULT_SORT: ClassVar[str] = "time_desc"

    site_id: int
    filters: Mapping[str, Any] = field(default_factory=dict)
    sort: str = "time_desc"

    @property
    def normalized_sort(self) -> str:
        return self.sort if self.sort in self.SORT_COLUMNS else self.DEFAULT_SORT

    @property
    def keyword(self) -> str:
        return normalize_history_keyword(self.filters.get("keyword"))

    def _conditions(self) -> Tuple[str, Tuple[Any, ...]]:
        conditions = ["site_id = ?"]
        params: list[Any] = [self.site_id]

        status = str(self.filters.get("status") or "").strip()
        if status and status != "all":
            conditions.append("status = ?")
            params.append(status)

        book_type = str(self.filters.get("book_type") or "").strip()
        if book_type and book_type != "all":
            conditions.append("book_type = ?")
            params.append(book_type)

        start_date = str(self.filters.get("start_date") or "").strip()
        if start_date:
            conditions.append("crawl_time >= ?")
            params.append(start_date)

        end_date = str(self.filters.get("end_date") or "").strip()
        if end_date:
            if "T" not in end_date:
                end_date += "T23:59:59"
            conditions.append("crawl_time <= ?")
            params.append(end_date)

        keyword = self.keyword
        literal = normalize_history_keyword_literal(
            self.filters.get("keyword_literal") or self.filters.get("keyword")
        )
        patterns = list(dict.fromkeys(
            f"%{key}%" for key in (keyword, literal) if key
        ))
        if patterns:
            columns = (
                "CRAWL_MATCH_NORM(COALESCE(novel_title,''))",
                "CRAWL_MATCH_NORM(COALESCE(novel_id,''))",
                "CRAWL_MATCH_NORM(COALESCE(pinyin,''))",
            )
            conditions.append(
                "(" + " OR ".join(
                    f"{column} LIKE ?" for column in columns for _ in patterns
                ) + ")"
            )
            params.extend(pattern for _ in columns for pattern in patterns)

        return " AND ".join(conditions), tuple(params)

    def where_clause(self) -> str:
        return "WHERE " + self._conditions()[0]

    @property
    def params(self) -> Tuple[Any, ...]:
        return self._conditions()[1]

    def order_by_clause(self) -> str:
        return "ORDER BY " + self.SORT_COLUMNS[self.normalized_sort]

    def count_sql(self) -> str:
        return f"SELECT COUNT(*) FROM crawl_history {self.where_clause()}"

    def paged_sql(self) -> str:
        return (
            f"SELECT * FROM crawl_history {self.where_clause()} "
            f"{self.order_by_clause()} LIMIT ? OFFSET ?"
        )

    def paged_params(self, limit: int, offset: int) -> Tuple[Any, ...]:
        """参数顺序与 ``paged_sql()`` 的占位符一致。"""
        return self.params + (max(1, int(limit)), max(0, int(offset)))

    def cache_parts(self, limit: int, offset: int) -> Tuple[Any, ...]:
        """供 ``make_cache_key()`` 构造稳定页缓存 key（P3.4 接入）。"""
        return (
            "crawl_history",
            self.site_id,
            tuple(sorted((str(k), str(v)) for k, v in self.filters.items() if v)),
            self.normalized_sort,
            int(limit),
            int(offset),
        )
