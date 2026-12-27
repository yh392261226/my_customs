"""
数据库管理器，负责处理书籍元数据的数据库存储
"""

import os
import sqlite3
import requests
import socket

import json
import time
from typing import Any, Dict, List, Optional, Tuple
from pathlib import Path
from datetime import datetime

from src.core.book import (
    Book,
    normalize_reading_status,
    normalize_series_index,
)
from src.config.config_manager import ConfigManager
from src.utils.error_codes import (
    CrawlErrorClassifier,
    DEFAULT_CRAWL_ERROR_CLASSIFIER,
    DEFAULT_RETRY_POLICY,
    RetryPolicy,
    retry_policy_from_config,
)
from src.utils.file_utils import FileUtils
from src.utils.logger import get_logger
from src.utils.string_utils import (
    match_like_pattern,
    normalize_match_text,
    register_sqlite_text_norm,
    to_simplified_text,
)
from src.utils.sql_builders import (
    ColumnSpec,
    CrawlHistoryQuery,
    LatestReadingProgressQuery,
    ReadingHistoryFilter,
    TableSchema,
    register_crawl_history_match_functions,
)

logger = get_logger(__name__)


def serial_mode_update_fields(enabled: bool, *, now: str) -> Dict[str, Any]:
    """P3.17：连载状态覆盖的字段字典（纯函数，DB 写入与 UI 快照共用）。"""
    return {
        "book_type": "连载" if enabled else "短篇",
        "serial_mode": 1 if enabled else 0,
        "last_update_time": now,
    }


def serial_mode_from_row(row: Any) -> bool:
    """P3.17：``serial_mode_update_fields`` 的读取侧，从查询结果行判定连载。

    ``check_novel_exists`` 直接返回 ``sqlite3.Row``，而 UI/历史数据源返回 dict；
    两者没有统一的 ``get`` 方法，故此处按列名访问并统一处理列缺失或 NULL，
    避免旧库快照被误判为需要全量重爬。
    """
    if row is None:
        return False
    try:
        if "serial_mode" not in row.keys():
            return False
        return bool(row["serial_mode"] or 0)
    except (AttributeError, KeyError, IndexError, TypeError):
        return False


def load_retry_policy() -> RetryPolicy:
    """P3.14：从配置构造重试策略；配置不可用时回退默认值（单一真源）。"""
    try:
        return retry_policy_from_config(ConfigManager.get_instance().get_config())
    except Exception as exc:
        logger.warning(f"读取爬取重试配置失败，使用默认策略: {exc}")
        return DEFAULT_RETRY_POLICY


# N2 统一底座的表结构声明：建表、索引、旧库补列共用同一份定义（P2.1–P2.3）
TASK_JOBS_SCHEMA = TableSchema(
    name="task_jobs",
    columns=(
        ColumnSpec("id", "TEXT PRIMARY KEY"),
        ColumnSpec("kind", "TEXT"),
        ColumnSpec("status", "TEXT"),
        ColumnSpec("payload", "TEXT"),
        ColumnSpec("progress", "REAL"),
        ColumnSpec("total", "INTEGER"),
        ColumnSpec("message", "TEXT"),
        ColumnSpec("error", "TEXT"),
        ColumnSpec("created_at", "TEXT"),
        ColumnSpec("updated_at", "TEXT"),
        ColumnSpec("started_at", "TEXT"),
        ColumnSpec("finished_at", "TEXT"),
        ColumnSpec("retry_count", "INTEGER DEFAULT 0"),
        ColumnSpec("concurrency_key", "TEXT"),
    ),
    indexes=(
        ("idx_task_jobs_status", "status"),
        ("idx_task_jobs_created", "created_at"),
    ),
)

OPERATION_LOG_SCHEMA = TableSchema(
    name="operation_log",
    columns=(
        ColumnSpec("operation_id", "TEXT PRIMARY KEY"),
        ColumnSpec("operation_type", "TEXT"),
        ColumnSpec("status", "TEXT"),
        ColumnSpec("target_count", "INTEGER"),
        ColumnSpec("success_count", "INTEGER"),
        ColumnSpec("fail_count", "INTEGER"),
        ColumnSpec("extra", "TEXT"),
        ColumnSpec("created_at", "TEXT"),
        ColumnSpec("finished_at", "TEXT"),
        ColumnSpec("undone_at", "TEXT"),
    ),
)

# N5 / P5.13：丛书与阅读状态字段，旧库补列与新库 CREATE TABLE 共用同一定义
BOOKS_N5_COLUMNS: Tuple[ColumnSpec, ...] = (
    ColumnSpec("series", "TEXT DEFAULT ''"),
    ColumnSpec("series_index", "REAL DEFAULT 0"),
    ColumnSpec("reading_status", "TEXT DEFAULT '未读'"),
)

# books 表写入列的单一真源：INSERT / UPDATE 的 SQL 与参数顺序都由此生成，
# 新增字段只需在此追加一列，避免四条写入语句各维护一份列清单。
BOOK_WRITE_COLUMNS: Tuple[str, ...] = (
    "path", "title", "pinyin", "author", "format", "add_date", "tags",
    "metadata", "file_size", "search_text", "categories",
    "series", "series_index", "reading_status",
)


def books_insert_sql(columns: Tuple[str, ...] = BOOK_WRITE_COLUMNS) -> str:
    """生成 books 表的 INSERT OR REPLACE 语句（纯函数）。"""
    return (
        f"INSERT OR REPLACE INTO books ({', '.join(columns)}) "
        f"VALUES ({', '.join('?' for _ in columns)})"
    )


# 更新时不改写 add_date（与既有 UPDATE 语句语义一致）
BOOK_UPDATE_COLUMNS: Tuple[str, ...] = tuple(
    name for name in BOOK_WRITE_COLUMNS if name != "add_date"
)


def books_update_sql(columns: Tuple[str, ...] = BOOK_UPDATE_COLUMNS) -> str:
    """生成按旧 path 定位的 UPDATE 语句；path 本身也允许被改写（纯函数）。"""
    assignments = ", ".join(f"{name} = ?" for name in columns)
    return f"UPDATE books SET {assignments} WHERE path = ?"


def book_write_params(values: Dict[str, Any],
                      columns: Tuple[str, ...] = BOOK_WRITE_COLUMNS) -> Tuple[Any, ...]:
    """按列顺序取出 INSERT 参数（纯函数）。"""
    return tuple(values.get(name) for name in columns)


def book_update_params(values: Dict[str, Any], where_path: str,
                       columns: Tuple[str, ...] = BOOK_UPDATE_COLUMNS) -> Tuple[Any, ...]:
    """按 UPDATE 的 SET 顺序取出参数，末尾补 WHERE path（纯函数）。"""
    return tuple(values.get(name) for name in columns) + (where_path,)


CRAWL_HISTORY_NEW_COLUMNS: Tuple[ColumnSpec, ...] = (
    ColumnSpec("file_size", "INTEGER DEFAULT 0"),
    ColumnSpec("error_code", "TEXT DEFAULT ''"),
    ColumnSpec("attempt", "INTEGER DEFAULT 0"),
    ColumnSpec("next_retry_at", "TEXT"),
)

# N5 / P5.11 智能书单：与 N2 表一样用声明式结构，建表/索引/旧库补列共用一个真源
SMART_BOOKLISTS_SCHEMA = TableSchema(
    name="smart_booklists",
    columns=(
        ColumnSpec("id", "INTEGER PRIMARY KEY AUTOINCREMENT"),
        ColumnSpec("name", "TEXT NOT NULL"),
        ColumnSpec("filter_json", "TEXT NOT NULL"),
        ColumnSpec("created_at", "TEXT NOT NULL"),
        ColumnSpec("updated_at", "TEXT NOT NULL"),
    ),
    indexes=(
        ("idx_smart_booklists_name", "name"),
        ("idx_smart_booklists_updated", "updated_at"),
    ),
)


def smart_booklist_filter_text(filters: Any) -> str:
    """把 ``FilterBar.get_filters()`` 结构规整成可持久化的 JSON 字符串（纯函数）。

    只保留非空条件并按键排序，保证「同样的筛选条件」得到同样的字符串，
    也允许直接传入已序列化好的 JSON 文本；非法输入一律退化为空条件 ``{}``。
    """
    if isinstance(filters, str):
        try:
            filters = json.loads(filters or "{}")
        except (ValueError, TypeError):
            return "{}"
    if not isinstance(filters, dict):
        return "{}"
    normalized = {
        str(key): str(value) for key, value in filters.items()
        if value is not None and str(value) != ""
    }
    return json.dumps(normalized, ensure_ascii=False, sort_keys=True)


def smart_booklist_filters(text: Any) -> Dict[str, str]:
    """从持久化的条件文本还原筛选字典；非法/缺失一律返回空条件（纯函数）。"""
    if isinstance(text, dict):
        parsed: Any = text
    else:
        try:
            parsed = json.loads(text or "{}")
        except (ValueError, TypeError):
            return {}
    if not isinstance(parsed, dict):
        return {}
    return {
        str(key): str(value) for key, value in parsed.items()
        if value is not None and str(value) != ""
    }


def smart_booklist_from_row(row: Any) -> Dict[str, Any]:
    """把查询结果行统一成书单字典，附带已解析的 ``filters``（纯函数）。

    ``sqlite3.Row``、dict、tuple 三种形态都支持，避免每个 CRUD 方法各写一遍列映射；
    列顺序以 ``SMART_BOOKLISTS_SCHEMA.column_names`` 为准。
    """
    if isinstance(row, dict):
        values = [row.get(name) for name in SMART_BOOKLISTS_SCHEMA.column_names]
    elif hasattr(row, "keys"):
        values = [row[name] for name in SMART_BOOKLISTS_SCHEMA.column_names]
    else:
        values = list(row)
    result = dict(zip(SMART_BOOKLISTS_SCHEMA.column_names, values))
    result["filters"] = smart_booklist_filters(result.get("filter_json"))
    return result

# 拼音转换工具
try:
    from pypinyin import pinyin, Style  # type: ignore[reportMissingImports]
    _PY_PINYIN_AVAILABLE = True
except Exception:
    _PY_PINYIN_AVAILABLE = False
    pinyin = None  # type: ignore[assignment]
    Style = None   # type: ignore[assignment]
    logger.warning("pypinyin库未安装，拼音功能将不可用")

def convert_to_pinyin(text: str) -> str:
    """
    将中文转换为拼音
    
    Args:
        text: 中文字符串
        
    Returns:
        str: 拼音字符串
    """
    if not _PY_PINYIN_AVAILABLE:
        return ""
    
    try:
        # 繁体先转简体，保证繁体书名生成的拼音与简体关键词一致
        text = to_simplified_text(text)
        # 使用普通风格，不带声调
        pinyin_list = pinyin(text, style=Style.NORMAL)  # type: ignore
        return "".join([item[0] for item in pinyin_list if item])
    except Exception as e:
        logger.error(f"拼音转换失败: {e}")
        return ""

class DatabaseManager:
    """数据库管理器类"""
    
    def __init__(self, db_path: Optional[str] = None):
        """
        初始化数据库管理器
        
        Args:
            db_path: 数据库文件路径，如果为None则使用配置中的路径
        """
        if db_path is None:
            config = ConfigManager.get_instance().get_config()
            self.db_path = os.path.expanduser(config["paths"]["database"])
        else:
            # 如果传入的是目录路径，则拼接完整的数据库文件路径
            if os.path.isdir(db_path):
                self.db_path = os.path.join(db_path, "database.sqlite")
            else:
                self.db_path = os.path.expanduser(db_path)
            
        # 确保数据库目录存在（如果是内存数据库则跳过）
        if self.db_path != ':memory:':
            os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        # P3.13：失败错误码分类器可注入，缺省与爬取管理器共用全局默认实例
        self._error_classifier: CrawlErrorClassifier = DEFAULT_CRAWL_ERROR_CLASSIFIER
        # P3.14：重试策略懒加载，缺省从配置构造；爬取管理器复用同一实例
        self._retry_policy: Optional[RetryPolicy] = None
        self._init_database()
    
    def get_db_path(self) -> str:
        """
        获取数据库文件路径
        
        Returns:
            str: 数据库文件路径
        """
        return self.db_path
    
    def _add_column_if_not_exists(self, cursor: sqlite3.Cursor, table_name: str, column_name: str, 
                                  column_type: str, default_value: str = "") -> None:
        """
        如果列不存在则添加列
        
        Args:
            cursor: 数据库游标
            table_name: 表名
            column_name: 列名
            column_type: 列类型
            default_value: 默认值
        """
        cursor.execute(f"PRAGMA table_info({table_name})")
        columns = [column[1] for column in cursor.fetchall()]
        if column_name not in columns:
            alter_sql = f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}"
            if default_value:
                alter_sql += f" DEFAULT {default_value}"
            cursor.execute(alter_sql)
            logger.info(f"已为{table_name}表添加{column_name}列")

    def _apply_column_migrations(
        self,
        cursor: sqlite3.Cursor,
        table_name: str,
        columns: Tuple[ColumnSpec, ...],
    ) -> None:
        """按声明为旧库补齐缺失列，复用已有的 ``_add_column_if_not_exists``。"""
        for column in columns:
            self._add_column_if_not_exists(
                cursor, table_name, column.name, column.definition
            )

    def _migrate_backfill_failed_error_codes(self, cursor: sqlite3.Cursor) -> int:
        """P3.13 一次性迁移：把旧库遗留的空 ``error_code`` 失败记录按错误信息补齐。

        复用 ``_run_migrations`` 的标记机制，避免每次构造 DB 都全表扫描。
        """
        cursor.execute(
            "SELECT id, error_message FROM crawl_history "
            "WHERE status = 'failed' AND (error_code IS NULL OR error_code = '')"
        )
        rows = cursor.fetchall()
        for row_id, message in rows:
            cursor.execute(
                "UPDATE crawl_history SET error_code = ? WHERE id = ?",
                (self.resolve_crawl_error_code(error_message=message or ""), row_id),
            )
        if rows:
            logger.info(f"已补齐 {len(rows)} 条失败爬取历史的错误码")
        return len(rows)

    def _apply_schema(self, cursor: sqlite3.Cursor, schema: TableSchema) -> None:
        """统一执行声明式表结构：建表、建索引、旧库补列。

        表结构以 ``TableSchema`` 为单一数据源，后续 P2.4+ 的读写逻辑
        直接复用 ``schema.column_names``，避免 SQL 字符串里重复列清单。
        """
        cursor.execute(schema.create_table_sql())
        for index_sql in schema.create_index_sqls():
            cursor.execute(index_sql)
        if schema.legacy_columns:
            self._apply_column_migrations(cursor, schema.name, schema.legacy_columns)

    # ---- N5 / P5.11 智能书单 CRUD（表结构与纯函数见模块顶部声明） ----

    def add_smart_booklist(self, name: str, filters: Any = None) -> Optional[int]:
        """新增书单，返回新 id；名称为空或写入失败返回 ``None``。"""
        cleaned = str(name or "").strip()
        if not cleaned:
            logger.warning("智能书单名称不能为空")
            return None
        now = datetime.now().isoformat()
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "INSERT INTO smart_booklists (name, filter_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    (cleaned, smart_booklist_filter_text(filters), now, now),
                )
                conn.commit()
                return int(cursor.lastrowid or 0) or None
        except sqlite3.Error as e:
            logger.error(f"新增智能书单失败: {e}")
            return None

    def get_smart_booklists(self) -> List[Dict[str, Any]]:
        """按最近更新倒序列出全部书单，每行附带已解析的 ``filters``。"""
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    "SELECT * FROM smart_booklists ORDER BY updated_at DESC, id DESC"
                ).fetchall()
                return [smart_booklist_from_row(row) for row in rows]
        except sqlite3.Error as e:
            logger.error(f"读取智能书单失败: {e}")
            return []

    def get_smart_booklist(self, booklist_id: int) -> Optional[Dict[str, Any]]:
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute(
                    "SELECT * FROM smart_booklists WHERE id = ?", (booklist_id,)
                ).fetchone()
                return smart_booklist_from_row(row) if row is not None else None
        except sqlite3.Error as e:
            logger.error(f"读取智能书单 {booklist_id} 失败: {e}")
            return None

    def update_smart_booklist(self, booklist_id: int, *, name: Optional[str] = None,
                              filters: Any = None) -> bool:
        """只更新传入的字段并刷新 ``updated_at``；无变更或 id 不存在返回 ``False``。"""
        assignments: List[str] = []
        params: List[Any] = []
        if name is not None:
            cleaned = str(name).strip()
            if not cleaned:
                logger.warning("智能书单名称不能为空")
                return False
            assignments.append("name = ?")
            params.append(cleaned)
        if filters is not None:
            assignments.append("filter_json = ?")
            params.append(smart_booklist_filter_text(filters))
        if not assignments:
            return False
        assignments.append("updated_at = ?")
        params.append(datetime.now().isoformat())
        params.append(booklist_id)
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute(
                    f"UPDATE smart_booklists SET {', '.join(assignments)} WHERE id = ?",
                    params,
                )
                conn.commit()
                return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"更新智能书单 {booklist_id} 失败: {e}")
            return False

    def delete_smart_booklist(self, booklist_id: int) -> bool:
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("DELETE FROM smart_booklists WHERE id = ?", (booklist_id,))
                conn.commit()
                return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"删除智能书单 {booklist_id} 失败: {e}")
            return False

    @staticmethod
    def _build_search_text(title: Any, author: Any, pinyin: Any, tags: Any,
                           categories: Any = "") -> str:
        """生成书的预归一化检索文本（标题/作者/拼音/标签/分类统一简繁与大小写）。

        写入时计算一次，搜索时只需对该列做 LIKE，避免每行每列调用 MATCH_NORM UDF。
        字段间用空格分隔；单个关键词只需落在任一字段即可命中，与原四列 OR 语义一致。
        """
        return " ".join(
            normalize_match_text(value or "")
            for value in (title, author, pinyin, tags, categories)
        )

    def _init_database(self) -> None:
        """初始化数据库表结构"""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            
            # 启用 WAL 模式以支持并发读写
            # WAL 模式允许多个读操作和一个写操作同时进行
            cursor.execute("PRAGMA journal_mode = WAL")
            logger.info("数据库 WAL 模式已启用，支持并发读写")
            
            # 设置繁忙超时（5秒），当数据库被锁定时等待最多5秒
            cursor.execute("PRAGMA busy_timeout = 5000")
            logger.info("数据库繁忙超时已设置为 5000ms")
            
            # 根据配置启用auto_vacuum以避免数据库臃肿
            config = ConfigManager.get_instance().get_config()
            auto_vacuum_enabled = config.get("advanced", {}).get("auto_vacuum_enabled", True)
            if auto_vacuum_enabled:
                cursor.execute("PRAGMA auto_vacuum = 1")
                logger.info("数据库自动清理已启用")
            else:
                cursor.execute("PRAGMA auto_vacuum = 0")
                logger.info("数据库自动清理已禁用")
            
            # 创建书籍表（删除last_read_date、reading_progress、total_pages、word_count字段）
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS books (
                    path TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    pinyin TEXT,
                    author TEXT NOT NULL,
                    format TEXT NOT NULL,
                    add_date TEXT NOT NULL,
                    tags TEXT,
                    metadata TEXT,
                    file_size INTEGER DEFAULT 0,  -- 新增文件大小字段，单位为字节
                    search_text TEXT DEFAULT '',  -- 预归一化的检索文本，避免搜索时逐行调用 UDF
                    categories TEXT DEFAULT '',   -- 题材分类，逗号分隔
                    series TEXT DEFAULT '',       -- P5.13 丛书名
                    series_index REAL DEFAULT 0,  -- P5.13 丛书内序号
                    reading_status TEXT DEFAULT '未读'  -- P5.13 阅读状态（未读/在读/已读/搁置）
                )
            """)
            # 兼容已有数据库：补建题材分类列
            self._add_column_if_not_exists(cursor, "books", "categories", "TEXT", "''")
            
            # 伪用户系统：用户、权限、归属表
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'user',
                    created_at TEXT NOT NULL
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS permissions (
                    key TEXT PRIMARY KEY,
                    description TEXT DEFAULT ''
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS user_permissions (
                    user_id INTEGER NOT NULL,
                    perm_key TEXT NOT NULL,
                    allowed INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY (user_id, perm_key),
                    FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
                    FOREIGN KEY (perm_key) REFERENCES permissions (key) ON DELETE CASCADE
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS user_books (
                    user_id INTEGER NOT NULL,
                    book_path TEXT NOT NULL,
                    PRIMARY KEY (user_id, book_path),
                    FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
                    FOREIGN KEY (book_path) REFERENCES books (path) ON DELETE CASCADE
                )
            """)
            # 完整权限预置（若不存在则插入）- 包含所有页面的按钮权限
            default_perms = [
                # 欢迎屏幕权限
                ('welcome.open_book', '欢迎屏幕.打开书籍'),
                ('welcome.browse_library', '欢迎屏幕.浏览书库'),
                ('welcome.get_books', '欢迎屏幕.获取书籍'),
                ('welcome.settings', '欢迎屏幕.打开设置'),
                ('welcome.statistics', '欢迎屏幕.打开统计'),
                ('welcome.help', '欢迎屏幕.打开帮助'),
                ('welcome.manage', '欢迎屏幕.管理用户'),
                ('welcome.exit', '欢迎屏幕.退出应用'),
                
                # 书架权限
                ('bookshelf.read', '书库.阅读书籍'),
                ('bookshelf.view_file', '书库.查看书籍文件'),
                ('bookshelf.delete_book', '书库.删除书籍'),
                ('bookshelf.add_book', '书库.添加书籍'),
                ('bookshelf.scan_directory', '书库.扫描目录添加书籍'),
                ('bookshelf.get_books', '书库.获取书籍页面'),
                ('bookshelf.search', '书库.搜索书籍'),
                ('bookshelf.sort', '书库.排序书籍'),
                ('bookshelf.batch_ops', '书库.批量操作书籍'),
                ('bookshelf.refresh', '书库.刷新书架'),
                
                # 文件资源管理器权限
                ('file_explorer.back', '文件资源管理器.返回上级目录'),
                ('file_explorer.go', '文件资源管理器.导航到路径'),
                ('file_explorer.home', '文件资源管理器.返回主目录'),
                ('file_explorer.select', '文件资源管理器.选择文件/目录'),
                ('file_explorer.cancel', '文件资源管理器.取消操作'),
                
                # 目录对话框权限
                ('directory_dialog.select', '目录对话框.选择目录'),
                ('directory_dialog.cancel', '目录对话框.取消操作'),
                
                # 文件选择器对话框权限
                ('file_chooser.select', '文件选择器对话框.选择文件'),
                ('file_chooser.cancel', '文件选择器对话框.取消操作'),
                ('file_chooser.add_file', '文件选择器对话框.添加文件'),
                
                # 获取书籍权限
                ('get_books.novel_sites', '获取书籍页面.小说网站管理'),
                ('get_books.proxy_settings', '获取书籍页面.代理设置'),
                ('get_books.back', '获取书籍页面.离开获取书籍'),
                
                # 设置权限
                ('settings.save', '设置中心.保存设置'),
                ('settings.cancel', '设置中心.取消设置'),
                ('settings.reset', '设置中心.重置设置'),
                ('settings.open', '设置中心.打开设置'),
                
                # 统计权限
                ('statistics.refresh', '统计页面.刷新统计'),
                ('statistics.export', '统计页面.导出统计'),
                ('statistics.reset', '统计页面.重置统计'),
                ('statistics.back', '统计页面.离开统计'),
                ('statistics.open', '统计页面.打开统计'),
                
                # 用户管理权限
                ('users.add_user', '用户管理.添加用户'),
                ('users.edit_user', '用户管理.编辑用户'),
                ('users.delete_user', '用户管理.删除用户'),
                ('users.set_permissions', '用户管理.设置权限'),
                ('users.view_permissions', '用户管理.查看权限'),
                ('users.back', '用户管理.离开管理用户与权限'),
                ('admin.manage_users', '用户管理.管理用户与权限'),
                                
                # 爬虫权限
                ('crawler.open', '打开爬取管理页面'),
                ('crawler.run', '执行爬取任务'),
                
                # 书签权限
                ('bookmarks.add', '书签.添加书签'),
                ('bookmarks.edit', '书签.编辑书签'),
                ('bookmarks.delete', '书签.删除书签'),
                ('bookmarks.view', '书签.查看书签'),
                
                # 帮助权限
                ('help.open', '打开帮助中心'),
                ('help.back', '离开帮助中心'),
                
                # 老板键权限
                ('boss_key.activate', '激活老板键'),
                ('boss_key.deactivate', '取消老板键')
            ]
            for k, d in default_perms:
                cursor.execute("INSERT OR IGNORE INTO permissions (key, description) VALUES (?, ?)", (k, d))
            # 默认超级管理员账号：admin/admin
            try:
                cursor.execute("SELECT id FROM users WHERE username = ?", ("admin",))
                row = cursor.fetchone()
                if not row:
                    cursor.execute(
                        "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
                        ("admin", self._hash_password("admin"), "superadmin", datetime.now().isoformat())
                    )
                    # 获取新创建的admin用户ID
                    cursor.execute("SELECT id FROM users WHERE username = ?", ("admin",))
                    admin_row = cursor.fetchone()
                    if admin_row:
                        admin_id = admin_row[0]
                        # 为admin用户分配文件资源管理器相关权限
                        file_explorer_perms = [
                            'file_explorer.back', 'file_explorer.go', 'file_explorer.home',
                            'file_explorer.select', 'file_explorer.cancel'
                        ]
                        for perm in file_explorer_perms:
                            cursor.execute(
                                "INSERT OR REPLACE INTO user_permissions (user_id, perm_key, allowed) VALUES (?, ?, 1)",
                                (admin_id, perm)
                            )
                        
                        # 为admin用户分配对话框相关权限
                        dialog_perms = [
                            'directory_dialog.select', 'directory_dialog.cancel',
                            'file_chooser.select', 'file_chooser.cancel', 'file_chooser.add_file'
                        ]
                        for perm in dialog_perms:
                            cursor.execute(
                                "INSERT OR REPLACE INTO user_permissions (user_id, perm_key, allowed) VALUES (?, ?, 1)",
                                (admin_id, perm)
                            )
            except Exception as _e:
                logger.warning(f"创建默认超级管理员失败（可忽略）：{_e}")
            
            # 创建阅读历史表
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS reading_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    book_path TEXT NOT NULL,
                    read_date TEXT NOT NULL,
                    duration INTEGER NOT NULL,
                    pages_read INTEGER DEFAULT 0,
                    user_id INTEGER DEFAULT 0,
                    reading_progress REAL DEFAULT 0,
                    total_pages INTEGER DEFAULT 0,
                    word_count INTEGER DEFAULT 0,
                    metadata TEXT,
                    FOREIGN KEY (book_path) REFERENCES books (path) ON DELETE CASCADE
                )
            """)
            
            # 创建书籍元数据表（每本书+每个用户只有一个metadata记录）
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS book_metadata (
                    book_path TEXT NOT NULL,
                    user_id INTEGER DEFAULT 0,
                    metadata TEXT NOT NULL,
                    last_updated TEXT NOT NULL,
                    PRIMARY KEY (book_path, user_id),
                    FOREIGN KEY (book_path) REFERENCES books (path) ON DELETE CASCADE
                )
            """)
            
            # 创建索引以提高查询性能
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_book_metadata_book_user ON book_metadata(book_path, user_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_book_metadata_user ON book_metadata(user_id)")
            
            # 创建书签表
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS bookmarks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    book_path TEXT NOT NULL,
                    position TEXT NOT NULL,
                    note TEXT DEFAULT '',
                    timestamp REAL NOT NULL,
                    created_date TEXT NOT NULL,
                    -- 新增：锚点字段（迁移时通过 PRAGMA+ALTER 添加）
                    anchor_text TEXT DEFAULT '',
                    anchor_hash TEXT DEFAULT '',
                    -- 新增：用户ID字段，支持多用户模式
                    user_id INTEGER DEFAULT 0,
                    FOREIGN KEY (book_path) REFERENCES books (path) ON DELETE CASCADE
                )
            """)
            
            # 创建书签索引
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_bookmarks_book ON bookmarks(book_path)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_bookmarks_timestamp ON bookmarks(timestamp)")
            # 迁移：检查并添加缺失的锚点列
            self._add_column_if_not_exists(cursor, "bookmarks", "anchor_text", "TEXT", "''")
            self._add_column_if_not_exists(cursor, "bookmarks", "anchor_hash", "TEXT", "''")
            
            # 检查并添加pinyin列（如果不存在）
            self._add_column_if_not_exists(cursor, "books", "pinyin", "TEXT")
            
            # 检查并添加tags列（如果不存在）
            self._add_column_if_not_exists(cursor, "books", "tags", "TEXT")
            
            # 检查并添加file_size列（如果不存在）
            self._add_column_if_not_exists(cursor, "books", "file_size", "INTEGER DEFAULT 0")

            # 检查并添加预归一化检索列（如果不存在）
            self._add_column_if_not_exists(cursor, "books", "search_text", "TEXT DEFAULT ''")

            # P5.13：丛书与阅读状态字段（新库建表已含，旧库在此补列并取默认值）
            self._apply_column_migrations(cursor, "books", BOOKS_N5_COLUMNS)

            # 旧库迁移：为存量书籍补填检索文本。只在首次升级时执行，
            # 之后新书/更新由 add_book、update_book 等写入路径维护。
            cursor.execute(
                "SELECT path, title, author, pinyin, tags FROM books "
                "WHERE search_text IS NULL OR search_text = ''"
            )
            pending_rows = cursor.fetchall()
            if pending_rows:
                for row in pending_rows:
                    cursor.execute(
                        "UPDATE books SET search_text = ? WHERE path = ?",
                        (self._build_search_text(row[1], row[2], row[3], row[4]), row[0]),
                    )
                conn.commit()
                logger.info(f"已为 {len(pending_rows)} 本存量书籍生成预归一化检索文本")

            # 创建索引以提高查询性能
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_books_title ON books(title)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_books_pinyin ON books(pinyin)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_books_author ON books(author)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_books_add_date ON books(add_date)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_history_date ON reading_history(read_date)")
            # 添加复合索引以优化联合查询
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_history_book_user ON reading_history(book_path, user_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_history_book_date ON reading_history(book_path, read_date)")
            # 添加格式索引用于筛选
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_books_format ON books(format)")
            
            # 创建代理设置表（支持多条记录）
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS proxy_settings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL DEFAULT '默认代理',
                    enabled BOOLEAN NOT NULL DEFAULT 0,
                    type TEXT NOT NULL DEFAULT 'HTTP',
                    host TEXT NOT NULL DEFAULT '127.0.0.1',
                    port TEXT NOT NULL DEFAULT '7890',
                    username TEXT DEFAULT '',
                    password TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            
            # 检查并添加缺失的字段
            self._add_column_if_not_exists(cursor, "proxy_settings", "name", "TEXT NOT NULL", "'默认代理'")
            self._add_column_if_not_exists(cursor, "proxy_settings", "created_at", "TEXT NOT NULL", "'2024-01-01T00:00:00'")

            # 插入代理数据（使用INSERT OR IGNORE避免重复）
            proxy_settings_data = [
                (1, '7892', 0, 'SOCKS5', '127.0.0.1', '7892', '', '', datetime.now().isoformat(), datetime.now().isoformat()),
                (2, '7890', 1, 'SOCKS5', '127.0.0.1', '7890', '', '', datetime.now().isoformat(), datetime.now().isoformat()),
                (3, '51837', 0, 'SOCKS5', '127.0.0.1', '51837', '', '', datetime.now().isoformat(), datetime.now().isoformat())
            ]
            
            for proxy_data in proxy_settings_data:
                cursor.execute(
                    "INSERT OR IGNORE INTO proxy_settings (id, name, enabled, type, host, port, username, password, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    proxy_data
                )
            
            # 创建书籍网站表
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS novel_sites (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    url TEXT NOT NULL,
                    storage_folder TEXT NOT NULL,
                    proxy_enabled BOOLEAN NOT NULL DEFAULT 0,
                    selectable_enabled BOOLEAN NOT NULL DEFAULT 1,
                    parser TEXT NOT NULL,
                    tags TEXT DEFAULT '',
                    rating INTEGER NOT NULL DEFAULT 2,  -- 星级评分，0-5，默认2星
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    book_id_example TEXT DEFAULT '',
                    url_pattern TEXT DEFAULT '',      -- URL模式，如 book/{novel_id}.html
                    auto_crawl_url TEXT DEFAULT '',   -- 自动爬取：指定的书籍列表页面/接口地址
                    auto_crawl_rule TEXT DEFAULT '',  -- 自动爬取：判断/过滤书籍链接的自定义规则
                    auto_crawl_pages INTEGER NOT NULL DEFAULT 1,  -- 自动爬取：最大抓取页数
                    auto_crawl_next_rule TEXT DEFAULT '',         -- 自动爬取：下一页规则（返回下一页地址）
                    auto_crawl_format TEXT DEFAULT '',            -- 自动爬取：数据格式 ''自动/json接口/html链接
                    auto_crawl_selector TEXT DEFAULT '',         -- 自动爬取：CSS选择器，用于限定只取页面某个区域
                    crawl_header_mode TEXT DEFAULT 'normal',     -- 爬取头：'normal'普通(桌面) / 'mobile'手机
                    one_click_crawl_enabled BOOLEAN NOT NULL DEFAULT 0, -- 一键爬取：是否纳入批量任务
                    format_enabled BOOLEAN NOT NULL DEFAULT 1  -- 格式化重排：该网站爬取的书籍是否重新排版（需总开关同时开启）
                )
            """)

            # 插入书籍网站表（使用INSERT OR IGNORE避免重复）
            novel_sites_data = [
                ('人妻小说网', 'https://www.renqixiaoshuo.net', '~/Documents/novels/datas', 1, 1, 'renqixiaoshuo_v2', '🔞成人', 0, '2025-10-30T20:57:48.693615', '2025-11-16T14:39:23.344214', '12345' ),
                
            ]
            
            for site_data in novel_sites_data:
                cursor.execute(
                    "INSERT OR IGNORE INTO novel_sites (name, url, storage_folder, proxy_enabled, selectable_enabled, parser, tags, rating, created_at, updated_at, book_id_example) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    site_data
                )
            
            # 创建爬取历史表
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS crawl_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    site_id INTEGER NOT NULL,
                    novel_id TEXT NOT NULL,
                    novel_title TEXT NOT NULL,
                    crawl_time TEXT NOT NULL,
                    status TEXT NOT NULL,
                    file_path TEXT,
                    error_message TEXT,
                    book_type TEXT DEFAULT '短篇',
                    chapter_count INTEGER DEFAULT 0,
                    last_chapter_index INTEGER DEFAULT -1,
                    last_chapter_title TEXT DEFAULT '',
                    content_hash TEXT DEFAULT '',
                    serial_mode BOOLEAN DEFAULT 0,
                    first_crawl_time TEXT,
                    last_update_time TEXT,
                    FOREIGN KEY (site_id) REFERENCES novel_sites (id) ON DELETE CASCADE
                )
            """)
            
            # 创建「已爬取书籍ID」账本表
            # 只记录"这个ID曾经成功爬取过"，与文件是否还存在、crawl_history是否被删无关，
            # 因此合并书籍（会删除源文件与源历史记录）后仍能判断为已爬取，避免重复爬取
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS crawled_novel_ids (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    site_id INTEGER NOT NULL,
                    novel_id TEXT NOT NULL,
                    novel_title TEXT DEFAULT '',
                    first_crawl_time TEXT NOT NULL,
                    last_crawl_time TEXT NOT NULL,
                    UNIQUE(site_id, novel_id)
                )
            """)
            
            # 创建「合并书籍溯源」表
            # 记录「合并后的书籍文件」由哪些原始站点 + 原始书籍ID组成。
            # 合并会删除源文件与源爬取历史，事后再想判断"这些ID爬过没有"就无从查起；
            # 有了这张表，即便账本被清空，也能反推出哪些原始ID已经爬过。
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS merged_book_sources (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    site_id INTEGER NOT NULL,
                    merged_file_path TEXT NOT NULL,
                    novel_id TEXT NOT NULL,
                    novel_title TEXT DEFAULT '',
                    merged_at TEXT NOT NULL,
                    UNIQUE(site_id, merged_file_path, novel_id)
                )
            """)

            # 数据库迁移记录表（保证一次性迁移只执行一次）
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    name TEXT PRIMARY KEY,
                    applied_at TEXT NOT NULL
                )
            """)

            # 创建索引
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_crawled_novel_ids_site_id ON crawled_novel_ids(site_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_merged_book_sources_site_id ON merged_book_sources(site_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_novel_sites_name ON novel_sites(name)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_novel_sites_url ON novel_sites(url)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_crawl_history_site_id ON crawl_history(site_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_crawl_history_novel_id ON crawl_history(novel_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_crawl_history_crawl_time ON crawl_history(crawl_time)")
            
             # 创建书籍网站备注表
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS novel_site_notes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    site_id INTEGER NOT NULL UNIQUE,
                    note_content TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (site_id) REFERENCES novel_sites (id) ON DELETE CASCADE
                )
            """)
            
            # 创建备注表索引
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_novel_site_notes_site_id ON novel_site_notes(site_id)")

            # N2 统一底座（P2.1–P2.3）：任务表、操作日志表与爬取历史扩展列
            self._apply_schema(cursor, TASK_JOBS_SCHEMA)
            self._apply_schema(cursor, OPERATION_LOG_SCHEMA)
            # N5 / P5.11：智能书单表（保存书架当前筛选条件，重启后仍在）
            self._apply_schema(cursor, SMART_BOOKLISTS_SCHEMA)
            self._apply_column_migrations(cursor, "crawl_history", CRAWL_HISTORY_NEW_COLUMNS)
            
            # 检查并添加novel_sites表的tags列（如果不存在）
            self._add_column_if_not_exists(cursor, "novel_sites", "tags", "TEXT", "''")
            
            # 检查并添加novel_sites表的selectable_enabled列（如果不存在）
            self._add_column_if_not_exists(cursor, "novel_sites", "selectable_enabled", "BOOLEAN NOT NULL", "1")
            
            # 检查并添加novel_sites表的book_id_example列（如果不存在）
            self._add_column_if_not_exists(cursor, "novel_sites", "book_id_example", "TEXT", "''")

            # 检查并添加novel_sites表的search_url列（如果不存在）— 搜索连接地址（用于搜索章节功能）
            self._add_column_if_not_exists(cursor, "novel_sites", "search_url", "TEXT", "''")
            
            # 检查并添加novel_sites表的rating列（如果不存在）
            self._add_column_if_not_exists(cursor, "novel_sites", "rating", "INTEGER NOT NULL", "2")
            
            # 检查并添加novel_sites表的status列（如果不存在）
            self._add_column_if_not_exists(cursor, "novel_sites", "status", "TEXT NOT NULL", "'正常'")
            
            # 检查并添加novel_sites表的url_pattern列（URL模式，{novel_id}为书籍ID占位符）
            # save_novel_site 会写入该列，但旧库可能没有，必须补建否则保存整站失败
            self._add_column_if_not_exists(cursor, "novel_sites", "url_pattern", "TEXT", "''")
            
            # 检查并添加novel_sites表的auto_crawl_url列（自动爬取：指定的书籍列表页面地址）
            self._add_column_if_not_exists(cursor, "novel_sites", "auto_crawl_url", "TEXT", "''")
            
            # 检查并添加novel_sites表的auto_crawl_rule列（自动爬取：判断/过滤书籍链接的自定义规则）
            self._add_column_if_not_exists(cursor, "novel_sites", "auto_crawl_rule", "TEXT", "''")
            
            # 检查并添加novel_sites表的auto_crawl_pages列（自动爬取：最大抓取页数）
            self._add_column_if_not_exists(cursor, "novel_sites", "auto_crawl_pages", "INTEGER NOT NULL", "1")
            
            # 检查并添加novel_sites表的auto_crawl_next_rule列（自动爬取：下一页规则）
            self._add_column_if_not_exists(cursor, "novel_sites", "auto_crawl_next_rule", "TEXT", "''")
            
            # 检查并添加novel_sites表的auto_crawl_format列（自动爬取：数据格式 自动/JSON接口/HTML链接）
            self._add_column_if_not_exists(cursor, "novel_sites", "auto_crawl_format", "TEXT", "''")
            
            # 检查并添加novel_sites表的auto_crawl_selector列（自动爬取：CSS选择器，限定抓取区域）
            self._add_column_if_not_exists(cursor, "novel_sites", "auto_crawl_selector", "TEXT", "''")

            # 检查并添加novel_sites表的crawl_header_mode列（爬取头：普通/手机；旧库默认普通）
            self._add_column_if_not_exists(cursor, "novel_sites", "crawl_header_mode", "TEXT", "'normal'")

            # 检查并添加novel_sites表的one_click_crawl_enabled列（一键爬取开关；旧库默认关闭）
            self._add_column_if_not_exists(cursor, "novel_sites", "one_click_crawl_enabled", "BOOLEAN NOT NULL", "0")

            # 检查并添加novel_sites表的format_enabled列（格式化重排开关；旧库默认开启，保持原有排版行为）
            self._add_column_if_not_exists(cursor, "novel_sites", "format_enabled", "BOOLEAN NOT NULL", "1")
            
            # 检查并添加crawl_history表的新字段（支持增量爬取）
            self._add_column_if_not_exists(cursor, "crawl_history", "book_type", "TEXT", "'短篇'")
            self._add_column_if_not_exists(cursor, "crawl_history", "chapter_count", "INTEGER", "0")
            self._add_column_if_not_exists(cursor, "crawl_history", "last_chapter_index", "INTEGER", "-1")
            self._add_column_if_not_exists(cursor, "crawl_history", "last_chapter_title", "TEXT", "''")
            self._add_column_if_not_exists(cursor, "crawl_history", "last_chapter_url", "TEXT", "''")
            self._add_column_if_not_exists(cursor, "crawl_history", "content_hash", "TEXT", "''")
            self._add_column_if_not_exists(cursor, "crawl_history", "serial_mode", "BOOLEAN", "0")
            self._add_column_if_not_exists(cursor, "crawl_history", "first_crawl_time", "TEXT")
            self._add_column_if_not_exists(cursor, "crawl_history", "last_update_time", "TEXT")
            self._add_column_if_not_exists(cursor, "crawl_history", "pinyin", "TEXT", "''")

            # 一次性迁移：把账本表补建前已存在的成功爬取历史回填到账本，
            # 否则这些书（尤其是之后又被合并、历史记录被删掉的）每次自动爬取都会被重复抓取
            self._run_migrations(cursor)

            conn.commit()

    def _has_migration(self, cursor: sqlite3.Cursor, name: str) -> bool:
        """判断指定的一次性迁移是否已经执行过"""
        cursor.execute("SELECT 1 FROM schema_migrations WHERE name = ?", (name,))
        return cursor.fetchone() is not None

    def _mark_migration(self, cursor: sqlite3.Cursor, name: str) -> None:
        """标记一次性迁移已执行"""
        cursor.execute(
            "INSERT OR IGNORE INTO schema_migrations (name, applied_at) VALUES (?, ?)",
            (name, datetime.now().isoformat()),
        )

    def _run_migrations(self, cursor: sqlite3.Cursor) -> None:
        """执行所有一次性数据库迁移"""
        migrations = (
            ('backfill_crawled_novel_ids_2026', self._migrate_backfill_crawled_novel_ids),
            ('rename_daily_crawl_to_one_click_2026', self._migrate_daily_crawl_to_one_click),
            ('backfill_failed_error_codes_2026', self._migrate_backfill_failed_error_codes),
        )
        for name, func in migrations:
            if self._has_migration(cursor, name):
                continue
            try:
                func(cursor)
                self._mark_migration(cursor, name)
            except Exception as e:
                logger.error(f"数据库迁移 {name} 执行失败: {e}")

    def _migrate_backfill_crawled_novel_ids(self, cursor: sqlite3.Cursor) -> None:
        """
        迁移：用 crawl_history 中已有的成功记录回填「已爬取书籍ID」账本

        账本表是后加的，在此之前爬的书都不在账本里；而其中不少书后来又被手动合并，
        合并会删掉源历史记录，导致再也查不到来源。因此这里在账本建好时
        把所有历史成功记录一次性补进去，让自动爬取的增量判断立刻生效。
        """
        cursor.execute("""
            INSERT OR IGNORE INTO crawled_novel_ids (site_id, novel_id, novel_title, first_crawl_time, last_crawl_time)
            SELECT site_id, novel_id, MAX(novel_title), MIN(crawl_time), MAX(crawl_time)
            FROM crawl_history
            WHERE status = 'success'
              AND novel_id IS NOT NULL
              AND novel_id <> ''
              AND novel_id NOT LIKE 'merged_%'
            GROUP BY site_id, novel_id
        """)
        logger.info(f"已爬取书籍ID账本回填完成，新增 {cursor.rowcount} 条记录")

    def _migrate_daily_crawl_to_one_click(self, cursor: sqlite3.Cursor) -> None:
        """一次性迁移：「每日爬取」更名为「一键爬取」后，把旧列的开关值复制到新列。

        旧列 daily_crawl_enabled 保留不删（SQLite 删列代价高且无必要），
        后续读写统一走 one_click_crawl_enabled，本迁移只执行一次，
        避免每次启动都用旧值覆盖用户之后修改过的设置。
        """
        cursor.execute("PRAGMA table_info(novel_sites)")
        columns = [row[1] for row in cursor.fetchall()]
        if "daily_crawl_enabled" in columns and "one_click_crawl_enabled" in columns:
            cursor.execute("UPDATE novel_sites SET one_click_crawl_enabled = daily_crawl_enabled")
            logger.info(f"一键爬取开关已从旧列迁移，共 {cursor.rowcount} 个网站")

    def _expand_merge_sources(self, cursor: sqlite3.Cursor, site_id: int,
                              sources: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """把合并来源展开为真实书籍ID。

        合并来源可能是上一次合并的产物（novel_id 为 merged_xxx 占位符），也可能
        只有文件路径没有 novel_id。两种情况都要展开/反查成原始ID，否则再次合并
        时原始书籍ID会永久丢失，自动爬取会把它们当成新书重新抓回。
        """
        expanded: List[Dict[str, Any]] = []
        seen = set()
        for src in sources:
            novel_id = str(src.get('novel_id') or '').strip()
            file_path = str(src.get('file_path') or '').strip()
            candidates: List[Dict[str, Any]] = []

            if novel_id and not novel_id.startswith('merged_'):
                candidates.append({
                    'novel_id': novel_id,
                    'novel_title': str(src.get('novel_title') or '').strip(),
                })
            elif file_path:
                norm_path = os.path.abspath(file_path)
                # 先查合并溯源表：把上一次合并登记过的原始ID继承到新产物
                cursor.execute(
                    "SELECT novel_id, novel_title FROM merged_book_sources "
                    "WHERE site_id = ? AND merged_file_path = ?",
                    (site_id, norm_path)
                )
                candidates.extend(
                    {'novel_id': row[0], 'novel_title': row[1] or ''}
                    for row in cursor.fetchall()
                )
                # 再按路径反查爬取历史，覆盖本地导入/未登记溯源的来源
                if not candidates:
                    cursor.execute(
                        "SELECT novel_id, novel_title FROM crawl_history "
                        "WHERE site_id = ? AND file_path = ? ORDER BY crawl_time DESC",
                        (site_id, norm_path)
                    )
                    candidates.extend(
                        {'novel_id': row[0], 'novel_title': row[1] or ''}
                        for row in cursor.fetchall()
                    )

            for item in candidates:
                real_id = str(item.get('novel_id') or '').strip()
                if not real_id or real_id.startswith('merged_') or real_id in seen:
                    continue
                seen.add(real_id)
                expanded.append({
                    'novel_id': real_id,
                    'novel_title': str(item.get('novel_title') or src.get('novel_title') or '').strip(),
                })
        return expanded

    def register_merged_sources(self, site_id: int, merged_file_path: str,
                                sources: List[Dict[str, Any]]) -> int:
        """
        登记一次合并的溯源信息（合并前调用，此时源记录还在）

        同时把源书籍ID写入「已爬取书籍ID」账本与「合并溯源」表：
          - 账本：让自动爬取下次跳过这些ID
          - 溯源表：账本被清空 / 需要反查这本书由哪些原始书组成时用得上

        Args:
            site_id: 来源站点ID
            merged_file_path: 合并后新书籍的文件路径
            sources: 源书籍列表，每项需含 novel_id，可选 novel_title

        Returns:
            int: 成功登记的源书籍数量
        """
        if not site_id or not merged_file_path or not sources:
            return 0

        now = datetime.now().isoformat()
        registered = 0
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                for src in self._expand_merge_sources(cursor, site_id, sources):
                    novel_id = src['novel_id']
                    novel_title = src['novel_title']

                    # 1) 账本
                    cursor.execute("""
                        INSERT INTO crawled_novel_ids (site_id, novel_id, novel_title, first_crawl_time, last_crawl_time)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(site_id, novel_id) DO UPDATE SET
                            last_crawl_time = excluded.last_crawl_time,
                            novel_title = CASE
                                WHEN excluded.novel_title <> '' THEN excluded.novel_title
                                ELSE crawled_novel_ids.novel_title END
                    """, (site_id, novel_id, novel_title, now, now))

                    # 2) 溯源表
                    cursor.execute("""
                        INSERT OR IGNORE INTO merged_book_sources
                            (site_id, merged_file_path, novel_id, novel_title, merged_at)
                        VALUES (?, ?, ?, ?, ?)
                    """, (site_id, merged_file_path, novel_id, novel_title, now))

                    registered += 1
                conn.commit()
        except sqlite3.Error as e:
            logger.error(f"登记合并溯源信息失败: {e}")
        return registered

    def get_merged_source_ids(self, site_id: int,
                              novel_ids: Optional[List[str]] = None) -> List[str]:
        """
        查询某站点「已被合并掉的原始书籍ID」

        用作账本的兜底：账本若被清空，仍能通过合并溯源表判断这些ID爬过了。

        Args:
            site_id: 站点ID
            novel_ids: 限定在这些ID内查询；为 None 时返回该站点全部

        Returns:
            List[str]: 已合并过的原始书籍ID列表
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                if novel_ids is None:
                    cursor.execute(
                        "SELECT DISTINCT novel_id FROM merged_book_sources WHERE site_id = ?",
                        (site_id,)
                    )
                    return [row[0] for row in cursor.fetchall()]

                result: List[str] = []
                chunk_size = 500
                for i in range(0, len(novel_ids), chunk_size):
                    chunk = novel_ids[i:i + chunk_size]
                    placeholders = ','.join('?' * len(chunk))
                    cursor.execute(
                        f"SELECT DISTINCT novel_id FROM merged_book_sources "
                        f"WHERE site_id = ? AND novel_id IN ({placeholders})",
                        [site_id] + list(chunk)
                    )
                    result.extend(row[0] for row in cursor.fetchall())
                return result
        except sqlite3.Error as e:
            logger.error(f"查询合并溯源记录失败: {e}")
            return []

    def register_merged_sources_by_paths(self, merged_file_path: str,
                                          source_paths: List[str]) -> int:
        """
        按源书籍的「文件路径」反查其来源站点与书籍ID，并登记合并溯源

        用于书库模式的合并入口：那些书在 UI 上只有路径，没有直接的 novel_id，
        需要通过 crawl_history.file_path 反查来源。合并后源历史记录会被删掉，
        因此必须在删除之前调用本方法，否则原始书籍ID就永久丢失了。

        Args:
            merged_file_path: 合并后新书籍的文件路径
            source_paths: 被合并的源书籍文件路径列表

        Returns:
            int: 成功登记的源书籍数量
        """
        if not merged_file_path or not source_paths:
            return 0
        try:
            source_map = self.get_crawl_history_source_map(source_paths)
        except Exception as e:
            logger.error(f"反查合并来源失败: {e}")
            return 0

        # 按站点归拢，逐站点登记
        grouped: Dict[int, List[Dict[str, Any]]] = {}
        for path in source_paths:
            info = source_map.get(os.path.abspath(path)) or {}
            site_id = info.get('site_id')
            novel_id = str(info.get('novel_id') or '').strip()
            if not site_id or (not novel_id and not path):
                continue
            grouped.setdefault(int(site_id), []).append({
                'novel_id': novel_id,
                'novel_title': os.path.splitext(os.path.basename(path))[0],
                'file_path': path,
            })

        registered = 0
        for site_id, sources in grouped.items():
            registered += self.register_merged_sources(site_id, merged_file_path, sources)
        return registered
    
    def _get_connection_with_retry(self, max_retries: int = 3) -> sqlite3.Connection:
        """
        获取数据库连接，支持重试机制
        
        Args:
            max_retries: 最大重试次数
            
        Returns:
            sqlite3.Connection: 数据库连接对象
            
        Raises:
            sqlite3.OperationalError: 连接失败时抛出异常
        """
        import time
        
        last_error = None
        for attempt in range(max_retries):
            try:
                conn = sqlite3.connect(self.db_path)
                # 设置繁忙超时
                conn.execute("PRAGMA busy_timeout = 5000")
                return conn
            except sqlite3.OperationalError as e:
                last_error = e
                if "database is locked" in str(e) and attempt < max_retries - 1:
                    wait_time = 0.1 * (2 ** attempt)  # 指数退避：0.1s, 0.2s, 0.4s
                    logger.warning(f"数据库被锁定，等待 {wait_time:.1f}s 后重试 (尝试 {attempt + 1}/{max_retries})")
                    time.sleep(wait_time)
                    continue
                else:
                    raise
        
        # 如果所有重试都失败，抛出最后一个错误
        raise last_error if last_error else sqlite3.OperationalError("无法连接到数据库")

    def _get_connection(self) -> sqlite3.Connection:
        """统一连接入口（带重试 + busy_timeout），供依赖注入的仓储复用。

        ``TagManager`` / ``PermissionManager`` 等以 ``with db._get_connection()``
        使用本方法；此前只有 ``_get_connection_with_retry`` 这个名字，导致用真实
        ``DatabaseManager`` 实例化这些仓储时抛 ``AttributeError``。
        """
        return self._get_connection_with_retry()

    def _build_minimal_metadata(self, book: Book) -> str:
        """
        构建精简的metadata JSON字符串
        
        Args:
            book: 书籍对象
            
        Returns:
            str: metadata JSON字符串
        """
        minimal_metadata = {}
        
        # 存储章节信息（列表结构，适合存储在metadata中）
        if book.chapters:
            minimal_metadata['chapters'] = book.chapters
        
        # 存储书签信息（列表结构，适合存储在metadata中）
        if book.bookmarks:
            minimal_metadata['bookmarks'] = book.bookmarks
        
        # 存储锚点信息（用于跨分页纠偏）
        if book.anchor_text:
            minimal_metadata['anchor_text'] = book.anchor_text
        
        if book.anchor_hash:
            minimal_metadata['anchor_hash'] = book.anchor_hash
        
        # 存储文件不存在标记（布尔值，适合存储在metadata中）
        if book.file_not_found:
            minimal_metadata['file_not_found'] = book.file_not_found
        
        # 存储PDF密码（敏感信息，适合存储在metadata中）
        if book.password:
            minimal_metadata['password'] = book.password
        
        # 注意：文件大小现在有专门的file_size字段存储，不再在metadata中重复存储
        # 这样可以避免数据冗余和不一致的问题
        
        # 确保metadata不为空时进行序列化
        return json.dumps(minimal_metadata) if minimal_metadata else ""
    
    def add_book(self, book: Book, user_id: Optional[int] = None) -> bool:
        """
        添加书籍到数据库
        
        Args:
            book: 书籍对象
            user_id: 可选，用户ID，用于多用户模式
            
        Returns:
            bool: 添加是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                tags_text = book.tags if book.tags else ""
                categories_text = ",".join(
                    c.strip() for c in getattr(book, "categories", []) if str(c).strip()
                )
                # 兜底：文件浏览器直接打开、API 直写等路径可能没有预先分类，
                # 这里在落库前补做一次，避免书籍永远没有分类。
                if not categories_text:
                    try:
                        from src.core.book_categories import classify_book_file
                        detected = classify_book_file(
                            book.path, title=book.title or "", tags=tags_text
                        )
                        if detected:
                            book.categories = detected
                            categories_text = ",".join(detected)
                    except Exception as exc:
                        logger.debug(f"入库时自动分类失败: {book.path}, 错误: {exc}")
                values = self._build_book_write_values(book)
                cursor.execute(books_insert_sql(), book_write_params(values))
                
                # 如果提供了用户ID，记录用户归属关系
                if user_id is not None:
                    cursor.execute("INSERT OR REPLACE INTO user_books (user_id, book_path) VALUES (?, ?)", (user_id, book.path))
                
                conn.commit()
                
                logger.info(f"书籍已添加到数据库: {book.title} (metadata大小: {len(values['metadata'] or '')} 字节)")
                return True
        except sqlite3.Error as e:
            logger.error(f"添加书籍到数据库失败: {e}")
            return False
    
    def get_book(self, book_path: str) -> Optional[Book]:
        """
        从数据库获取书籍
        
        Args:
            book_path: 书籍路径
            
        Returns:
            Optional[Book]: 书籍对象，如果不存在则返回None
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM books WHERE path = ?", (book_path,))
                row = cursor.fetchone()
                
                if row:
                    return self._row_to_book(row)
                return None
        except sqlite3.Error as e:
            logger.error(f"从数据库获取书籍失败: {e}")
            return None
    
    def get_all_books(self) -> List[Book]:
        """
        获取所有书籍（不区分用户）
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM books ORDER BY pinyin ASC")
                rows = cursor.fetchall()
                return [self._row_to_book(row) for row in rows if row]
        except sqlite3.Error as e:
            logger.error(f"获取所有书籍失败: {e}")
            return []

    def get_books_minimal(self) -> List[Dict[str, Any]]:
        """一次性读取所有书籍的元数据字段，供书架批量比对（替代逐本 get_book 连接）"""
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT path, title, author, pinyin, tags, format, add_date, file_size, categories "
                    "FROM books"
                )
                return [dict(row) for row in cursor.fetchall()]
        except sqlite3.Error as e:
            logger.error(f"读取书籍元数据失败: {e}")
            return []

    def _build_book_write_values(self, book: Book) -> Dict[str, Any]:
        """构建写入 books 表的字段，供 add_book / update_book / save_books_batch 共用"""
        pinyin_text = convert_to_pinyin(book.title) if book.title else ""
        tags_text = book.tags if book.tags else ""
        categories_text = ",".join(
            c.strip() for c in getattr(book, "categories", []) if str(c).strip()
        )
        return {
            "path": book.path,
            "title": book.title,
            "pinyin": pinyin_text,
            "author": book.author,
            "format": book.format,
            "add_date": book.add_date,
            "tags": tags_text,
            "metadata": self._build_minimal_metadata(book),
            "file_size": book.file_size,
            "search_text": self._build_search_text(book.title, book.author, pinyin_text, tags_text, categories_text),
            "categories": categories_text,
            "series": str(getattr(book, "series", "") or "").strip(),
            "series_index": normalize_series_index(getattr(book, "series_index", 0)),
            "reading_status": normalize_reading_status(getattr(book, "reading_status", "")),
        }

    def save_books_batch(self, books_to_add: List[Book], books_to_update: List[Book],
                         user_id: Optional[int] = None) -> bool:
        """在单个连接/事务内批量写入书籍，替代逐本 add_book / update_book"""
        if not books_to_add and not books_to_update:
            return True
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                for book in books_to_add:
                    values = self._build_book_write_values(book)
                    cursor.execute(books_insert_sql(), book_write_params(values))
                    if user_id is not None:
                        cursor.execute(
                            "INSERT OR REPLACE INTO user_books (user_id, book_path) VALUES (?, ?)",
                            (user_id, book.path),
                        )
                for book in books_to_update:
                    values = self._build_book_write_values(book)
                    cursor.execute(books_update_sql(), book_update_params(values, book.path))
                conn.commit()
            return True
        except sqlite3.Error as e:
            logger.error(f"批量保存书籍失败: {e}")
            return False

    def get_books_for_user(self, user_id: int) -> List[Book]:
        """
        获取某用户的书籍列表（根据 user_books 归属表）
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT b.* FROM books b
                    JOIN user_books ub ON ub.book_path = b.path
                    WHERE ub.user_id = ?
                    ORDER BY b.pinyin ASC
                """, (user_id,))
                rows = cursor.fetchall()
                return [self._row_to_book(row) for row in rows if row]
        except sqlite3.Error as e:
            logger.error(f"按用户获取书籍失败: {e}")
            return []
    
    @staticmethod
    def _escape_like(text: str) -> str:
        """
        转义 LIKE 模式中的通配符，使 % 和 _ 按字面量参与匹配
        
        Args:
            text: 原始关键词
            
        Returns:
            str: 转义后的字符串
        """
        return text.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    
    def search_books_by_keyword(self,
                                keyword: str,
                                user_id: Optional[int] = None,
                                is_admin: bool = False,
                                file_format: Optional[str] = None) -> List[Book]:
        """
        按关键词搜索书籍（标题 / 作者 / 标签 / 拼音）
        
        关键词匹配、用户权限过滤、格式过滤全部下推到数据库执行，只返回命中的
        记录。相比“先取出全部书籍再在 Python 中逐本比对”，避免了上万本书的
        全量加载与内存遍历。
        
        Args:
            keyword: 搜索关键词
            user_id: 当前用户ID
            is_admin: 是否超级管理员（可看全部书籍）
            file_format: 可选的格式过滤，如 ".txt"
            
        Returns:
            List[Book]: 命中的书籍列表
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                register_sqlite_text_norm(conn)
                cursor = conn.cursor()
                
                pattern = match_like_pattern(keyword)
                params: List[Any] = [pattern]
                
                # search_text 在写入时已按同一规则归一化，这里只做一次 LIKE，
                # 避免原先每行每列调用 MATCH_NORM Python UDF 导致索引失效与全表 UDF 开销
                sql = """
                    SELECT b.* FROM books b
                    WHERE b.search_text LIKE ? ESCAPE '\\'
                """
                
                # 权限过滤：非管理员只能检索归属自己的书籍
                if not is_admin:
                    if user_id is None:
                        return []
                    sql += """
                        AND EXISTS (
                            SELECT 1 FROM user_books ub
                            WHERE ub.book_path = b.path AND ub.user_id = ?
                        )
                    """
                    params.append(user_id)
                
                if file_format:
                    sql += " AND b.format = ?"
                    params.append(file_format.lower())
                
                sql += " ORDER BY b.pinyin ASC"
                
                cursor.execute(sql, params)
                return [self._row_to_book(row) for row in cursor.fetchall() if row]
        except sqlite3.Error as e:
            logger.error(f"搜索书籍失败: {e}")
            return []

    def get_latest_reading_progress_rows(
        self, user_id: Optional[int] = None
    ) -> Dict[str, Dict[str, Any]]:
        """返回每本书最新的一条阅读进度，按书籍路径索引。

        ``user_id`` 为 ``None`` 时把所有用户视为同一视图，按 ``book_path``
        取最新记录；指定用户时只取该用户记录并按 ``book_path + user_id``
        分组。SQL 由 ``LatestReadingProgressQuery`` 统一构建，避免与其他
        书架查询重复窗口函数逻辑。
        """
        query = LatestReadingProgressQuery(
            user_id=user_id,
            partition_by_user=user_id is not None,
        )
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(query.latest_rows_sql(), query.params).fetchall()
                return {
                    str(row["book_path"]): {
                        "book_path": str(row["book_path"]),
                        "last_read_date": row["last_read_date"],
                        "reading_progress": row["reading_progress"] or 0,
                        "total_pages": row["total_pages"] or 0,
                        "word_count": row["word_count"] or 0,
                    }
                    for row in rows
                }
        except sqlite3.Error as exc:
            logger.error(f"获取最新阅读进度失败: {exc}")
            return {}

    def get_all_books_with_reading_info(self, user_id: Optional[int] = None) -> List[tuple]:
        """
        批量获取所有书籍及其阅读信息（性能优化版本）

        Args:
            user_id: 用户ID，如果为None则获取所有书籍

        Returns:
            List[tuple]: 书籍和阅读信息的元组列表 [(book, reading_info), ...]
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()

                progress_query = LatestReadingProgressQuery(
                    user_id=user_id,
                    partition_by_user=user_id is not None,
                )
                select_clause = """
                    SELECT
                        b.*,
                        bm.metadata as reading_metadata,
                        rh.last_read_date,
                        rh.reading_progress,
                        rh.total_pages,
                        rh.word_count
                """
                if user_id is None:
                    # 非多用户模式或超级管理员：获取所有书籍及阅读信息
                    from_clause = """
                        FROM books b
                        LEFT JOIN book_metadata bm
                            ON b.path = bm.book_path AND bm.user_id = 0
                    """
                    query_params: tuple = ()
                else:
                    # 多用户模式：获取用户书籍及阅读信息
                    from_clause = """
                        FROM books b
                        JOIN user_books ub
                            ON ub.book_path = b.path AND ub.user_id = ?
                        LEFT JOIN book_metadata bm
                            ON b.path = bm.book_path AND bm.user_id = ?
                    """
                    query_params = (user_id, user_id)

                query = f"""
                    {select_clause}
                    {from_clause}
                    {progress_query.left_join_sql(alias="rh", book_column="b.path")}
                    ORDER BY b.pinyin ASC
                """
                cursor.execute(query, query_params + progress_query.params)

                rows = cursor.fetchall()
                results = []

                for row in rows:
                    try:
                        # 将行转换为Book对象
                        book = self._row_to_book(row)

                        # 构建阅读信息
                        reading_info = {}

                        # 优先从book_metadata获取
                        if row['reading_metadata']:
                            try:
                                metadata = json.loads(row['reading_metadata'])
                                reading_info = {
                                    'last_read_date': metadata.get('last_read_date'),
                                    'reading_progress': metadata.get('reading_progress', 0),
                                    'total_pages': metadata.get('total_pages', 0),
                                    'word_count': metadata.get('word_count', 0),
                                    'current_page': metadata.get('current_page', 0),
                                    'current_position': metadata.get('current_position', 0),
                                    'anchor_text': metadata.get('anchor_text', ''),
                                    'anchor_hash': metadata.get('anchor_hash', '')
                                }
                            except (json.JSONDecodeError, KeyError):
                                # 解析失败，使用reading_history的数据
                                pass

                        # 如果book_metadata没有数据或解析失败，使用reading_history的数据
                        if not reading_info and row['last_read_date']:
                            reading_info = {
                                'last_read_date': row['last_read_date'],
                                'reading_progress': row['reading_progress'] if row['reading_progress'] else 0,
                                'total_pages': row['total_pages'] if row['total_pages'] else 0,
                                'word_count': row['word_count'] if row['word_count'] else 0
                            }

                        results.append((book, reading_info))
                    except Exception as e:  # noqa: BLE001
                        # 单本书籍记录异常（如 path 无合法扩展名导致 Book 构造失败）
                        # 不应使整批书架加载失败而整体空白，跳过该记录并告警。
                        logger.warning(f"跳过无法加载的书籍记录(path={row.get('path')}): {e}")
                        continue

                return results

        except sqlite3.Error as e:
            logger.error(f"批量获取书籍和阅读信息失败: {e}")
            return []
    
    def update_book(self, book: Book, old_path: Optional[str] = None) -> bool:
        """
        更新书籍信息
        
        Args:
            book: 书籍对象
            old_path: 可选的原书籍路径，用于路径更新时的定位
            
        Returns:
            bool: 更新是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()

                # 如果提供了旧路径，使用旧路径作为WHERE条件（用于路径更新）
                where_path = old_path if old_path is not None else book.path

                values = self._build_book_write_values(book)
                cursor.execute(books_update_sql(), book_update_params(values, where_path))
                conn.commit()
                
                success = cursor.rowcount > 0
                if success:
                    logger.info(f"书籍信息已更新: {book.title} (metadata大小: {len(values['metadata'] or '')} 字节)")
                
                return success
        except sqlite3.Error as e:
            logger.error(f"更新书籍信息失败: {e}")
            return False

    def update_book_series_status(self, book_path: str, *, series: Optional[str] = None,
                                  series_index: Any = None,
                                  reading_status: Optional[str] = None) -> bool:
        """P5.13：只更新丛书 / 阅读状态三个字段，供批量改状态与丛书编辑复用。

        与 ``update_book_categories`` 同属局部更新入口，不重算 metadata 与
        search_text；未传入的字段保持原值，非法状态/序号由归一化纯函数兜底。
        """
        assignments: List[str] = []
        params: List[Any] = []
        if series is not None:
            assignments.append("series = ?")
            params.append(str(series).strip())
        if series_index is not None:
            assignments.append("series_index = ?")
            params.append(normalize_series_index(series_index))
        if reading_status is not None:
            assignments.append("reading_status = ?")
            params.append(normalize_reading_status(reading_status))
        if not assignments:
            return False
        params.append(book_path)
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute(
                    f"UPDATE books SET {', '.join(assignments)} WHERE path = ?", params
                )
                conn.commit()
                return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"更新书籍丛书/阅读状态失败: {e}")
            return False

    def update_book_categories(self, book_path: str, categories: Any) -> bool:
        """只更新题材分类及对应的检索文本（爬取增量更新时使用）。"""
        from src.core.book_categories import categories_to_storage

        stored = categories_to_storage(categories)
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                row = cursor.execute(
                    "SELECT title, author, pinyin, tags FROM books WHERE path = ?", (book_path,)
                ).fetchone()
                if row is None:
                    return False
                search_text = self._build_search_text(row[0], row[1], row[2], row[3], stored)
                cursor.execute(
                    "UPDATE books SET categories = ?, search_text = ? WHERE path = ?",
                    (stored, search_text, book_path),
                )
                conn.commit()
                return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"更新书籍分类失败: {e}")
            return False
    
    def delete_book(self, book_path: str, cleanup_associated: bool = True,
                    *, recycle: bool = True, recycle_file: bool = True,
                    operation: str = "delete", reason: str = "",
                    batch_id: Optional[str] = None) -> bool:
        """
        删除书籍（含关联数据清理）。

        默认经由统一的 :class:`src.core.recycle_bin.RecycleBin` 处理：删除前会
        完整快照书籍行与关联数据、把物理文件移入应用回收站目录，之后可在
        「回收站」中恢复或按批次撤销。这样任何调用方（书库、批量操作、去重、
        合并、爬取管理、Web API）删除的书籍都不会被真正抹掉。

        Args:
            book_path: 书籍路径
            cleanup_associated: 是否同时清理关联表（user_books等），默认True
            recycle: 是否写入回收站；仅在底层维护等特殊场景传 False
            recycle_file: 是否把物理文件一并移入应用回收站目录
            operation: 操作类型（delete / deduplicate / merge / batch_merge / missing）
            reason: 附加说明
            batch_id: 所属操作批次，批量操作共用一个 id 时可整体撤销

        Returns:
            bool: 删除是否成功
        """
        if recycle:
            try:
                from src.core.recycle_bin import get_recycle_bin
                trashed = get_recycle_bin(self).trash_book(
                    book_path,
                    delete_file=recycle_file,
                    operation=operation,
                    reason=reason,
                    batch_id=batch_id,
                    cleanup_associated=cleanup_associated,
                )
                if trashed:
                    return True
                # 库中无记录且文件已不存在：继续走原有逻辑保证幂等
            except Exception as e:
                logger.error(f"写入回收站失败，回退为直接删除: {book_path}: {e}")

        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                
                # 【修复】先删除关联表数据
                if cleanup_associated:
                    # 删除用户书籍关联
                    cursor.execute("DELETE FROM user_books WHERE book_path = ?", (book_path,))
                    # 删除阅读进度（如果有）
                    try:
                        cursor.execute("DELETE FROM reading_progress WHERE book_path = ?", (book_path,))
                    except sqlite3.OperationalError:
                        pass  # 表可能不存在，忽略
                
                # 删除主表数据
                cursor.execute("DELETE FROM books WHERE path = ?", (book_path,))
                conn.commit()
                
                deleted = cursor.rowcount > 0
                if deleted:
                    logger.info(f"已删除书籍及关联数据: {book_path}")
                return deleted
        except sqlite3.Error as e:
            logger.error(f"删除书籍失败: {e}")
            return False
    
    def search_books(self, keyword: str, format: Optional[str] = None) -> List[Book]:
        """
        搜索书籍（按标题、拼音、作者和标签）
        
        Args:
            keyword: 搜索关键词（支持英文逗号分割多个关键词）
            format: 可选，文件格式筛选
            
        Returns:
            List[Book]: 匹配的书籍列表
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                register_sqlite_text_norm(conn)
                cursor = conn.cursor()
                
                # 支持使用英文逗号分割多个关键词
                keywords = [k.strip() for k in keyword.split(',') if k.strip()]
                
                if not keywords:
                    # 如果没有有效关键词，返回空列表
                    return []
                
                # 构建SQL查询条件
                conditions = []
                params = []
                
                # 为每个关键词构建搜索条件
                for k in keywords:
                    # 检索文本在写入时已统一简繁与大小写，每个关键词只需一次 LIKE
                    conditions.append("search_text LIKE ? ESCAPE '\\'")
                    params.append(match_like_pattern(k))
                
                # 组合所有条件（OR关系）
                where_clause = " OR ".join(conditions)
                
                if format:
                    sql = f"""
                        SELECT * FROM books 
                        WHERE ({where_clause}) AND format = ?
                        ORDER BY add_date DESC
                    """
                    params.append(format.lower())
                else:
                    sql = f"""
                        SELECT * FROM books 
                        WHERE {where_clause}
                        ORDER BY add_date DESC
                    """
                
                cursor.execute(sql, params)
                rows = cursor.fetchall()
                
                return [self._row_to_book(row) for row in rows if row]
        except sqlite3.Error as e:
            logger.error(f"搜索书籍失败: {e}")
            return []
    
    def get_sorted_books(self, sort_key: str, reverse: bool = False) -> List[Book]:
        """
        获取排序后的书籍列表（使用数据库排序）
        
        Args:
            sort_key: 排序键，可选值为"title", "author", "add_date", "last_read_date", "progress"
            reverse: 是否倒序
            
        Returns:
            List[Book]: 排序后的书籍列表
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                
                # 构建排序SQL
                order_by_clause = self._build_order_by_clause(sort_key, reverse)
                
                cursor.execute(f"SELECT * FROM books {order_by_clause}")
                rows = cursor.fetchall()
                
                return [self._row_to_book(row) for row in rows if row]
        except sqlite3.Error as e:
            logger.error(f"获取排序书籍失败: {e}")
            return []
    
    def _build_order_by_clause(self, sort_key: str, reverse: bool) -> str:
        """
        构建ORDER BY子句
        
        Args:
            sort_key: 排序键
            reverse: 是否倒序
            
        Returns:
            str: ORDER BY子句
        """
        # 字段映射
        field_mapping = {
            "title": "pinyin",  # 按书名排序时使用拼音字段
            "author": "author", 
            "add_date": "add_date",
            "last_read_date": "last_read_date",
            "progress": "reading_progress"
        }
        
        # 默认排序字段
        field = field_mapping.get(sort_key, "add_date")
        
        # 排序方向
        direction = "DESC" if reverse else "ASC"
        
        # 特殊处理：对于title，如果pinyin字段为空，则使用title字段
        if sort_key == "title":
            return f"ORDER BY CASE WHEN {field} IS NULL OR {field} = '' THEN title ELSE {field} END {direction}"
        
        # 特殊处理：对于last_read_date，NULL值排在最后
        if sort_key == "last_read_date":
            return f"ORDER BY CASE WHEN {field} IS NULL THEN 1 ELSE 0 END, {field} {direction}"
        
        # 特殊处理：对于progress，NULL值排在最后
        if sort_key == "progress":
            return f"ORDER BY CASE WHEN {field} IS NULL THEN 1 ELSE 0 END, {field} {direction}"
        
        return f"ORDER BY {field} {direction}"
    
    def add_reading_record(self, book_path: str, duration: int, pages_read: int = 0, 
                          user_id: Optional[int] = None) -> bool:
        """
        添加阅读记录（已优化：不再包含metadata字段，metadata由专门的book_metadata表管理）
        
        Args:
            book_path: 书籍路径
            duration: 阅读时长（秒）
            pages_read: 阅读页数
            user_id: 用户ID，如果为None则使用默认值0
            
        Returns:
            bool: 添加是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                
                # 设置用户ID（多用户模式关闭时使用0）
                user_id_value = user_id if user_id is not None else 0
                
                # 获取当前时间
                current_time = datetime.now().isoformat()
                
                # 从新的book_metadata表获取阅读进度相关信息
                reading_progress = 0
                total_pages = 0
                word_count = 0
                
                # 尝试从book_metadata表获取最新的元数据
                metadata_json = self.get_book_metadata(book_path, user_id_value)
                if metadata_json:
                    try:
                        metadata_dict = json.loads(metadata_json)
                        reading_progress = metadata_dict.get('reading_progress', 0)
                        total_pages = metadata_dict.get('total_pages', 0)
                        word_count = metadata_dict.get('word_count', 0)
                    except (json.JSONDecodeError, KeyError):
                        # 如果解析失败，使用默认值
                        pass
                
                cursor.execute("""
                    INSERT INTO reading_history (book_path, read_date, duration, pages_read, 
                                                user_id, reading_progress, total_pages, word_count)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    book_path,
                    current_time,
                    duration,
                    pages_read,
                    user_id_value,
                    reading_progress,
                    total_pages,
                    word_count
                ))
                
                # 同时更新book_metadata表中的最后阅读时间
                # 从book_metadata表获取现有的元数据
                existing_metadata_json = self.get_book_metadata(book_path, user_id_value)
                existing_metadata = {}
                if existing_metadata_json:
                    try:
                        existing_metadata = json.loads(existing_metadata_json)
                    except json.JSONDecodeError:
                        pass
                
                # 更新最后阅读时间
                existing_metadata['last_read_date'] = current_time
                
                # 保存更新后的元数据
                updated_metadata_json = json.dumps(existing_metadata, ensure_ascii=False)
                cursor.execute("""
                    INSERT OR REPLACE INTO book_metadata (book_path, user_id, metadata, last_updated)
                    VALUES (?, ?, ?, ?)
                """, (
                    book_path,
                    user_id_value,
                    updated_metadata_json,
                    current_time
                ))
                
                conn.commit()
                return True
        except sqlite3.Error as e:
            logger.error(f"添加阅读记录失败: {e}")
            return False
    
    def get_reading_history(self, book_path: Optional[str] = None, limit: Optional[int] = None, 
                           user_id: Optional[int] = None) -> List[Dict[str, Any]]:
        """
        获取阅读历史记录
        
        Args:
            book_path: 可选，指定书籍路径
            limit: 可选，返回的记录数量限制，如果为None则返回所有记录
            user_id: 可选，用户ID，如果为None则不按用户过滤
            
        Returns:
            List[Dict[str, Any]]: 阅读历史记录列表
        """
        # 历史查询沿用原有语义：仅当 user_id > 0 时按用户过滤。
        # 删除历史则允许显式传入 user_id=0，由调用方决定。
        history_filter = ReadingHistoryFilter(
            book_path=book_path,
            user_id=user_id if user_id is not None and user_id > 0 else None,
        )
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()

                query = (
                    "SELECT * FROM reading_history"
                    f"{history_filter.where_clause()} ORDER BY read_date DESC"
                )
                params = list(history_filter.params)
                if limit is not None:
                    query += " LIMIT ?"
                    params.append(limit)

                cursor.execute(query, params)
                rows = cursor.fetchall()
                return [dict(row) for row in rows if row]
        except sqlite3.Error as e:
            logger.error(f"获取阅读历史记录失败: {e}")
            return []

    def delete_reading_history(
        self,
        book_path: Optional[str] = None,
        user_id: Optional[int] = None,
    ) -> int:
        """按书籍和用户删除阅读历史，返回受影响行数。

        ``book_path`` 为 ``None`` 时删除全部匹配用户的历史；``user_id``
        为 ``None`` 时不按用户过滤。筛选条件由公共的
        ``ReadingHistoryFilter`` 构建，避免查询/删除各自拼 SQL。
        """
        normalized_path = (
            os.path.abspath(os.path.expanduser(book_path)) if book_path else None
        )
        history_filter = ReadingHistoryFilter(
            book_path=normalized_path,
            user_id=user_id,
        )
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute(
                    f"DELETE FROM reading_history{history_filter.where_clause()}",
                    history_filter.params,
                )
                deleted = cursor.rowcount
                conn.commit()
                return max(deleted, 0)
        except sqlite3.Error as e:
            logger.error(f"删除阅读历史记录失败: {e}")
            return 0

    def get_latest_reading_record(self, book_path: str, user_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """
        获取指定书籍的最新阅读记录
        
        Args:
            book_path: 书籍路径
            user_id: 可选，用户ID，如果为None则不按用户过滤
            
        Returns:
            Optional[Dict[str, Any]]: 最新的阅读记录，如果不存在则返回None
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                
                query = "SELECT * FROM reading_history WHERE book_path = ?"
                params = [book_path]
                
                if user_id is not None and user_id > 0:
                    query += " AND user_id = ?"
                    params.append(str(user_id))
                
                query += " ORDER BY read_date DESC LIMIT 1"
                
                cursor.execute(query, params)
                row = cursor.fetchone()
                
                if row:
                    record = dict(row)
                    # 将read_date作为last_read_date返回，保持接口兼容性
                    record['last_read_date'] = record.get('read_date')
                    return record
                return None
        except sqlite3.Error as e:
            logger.error(f"获取最新阅读记录失败: {e}")
            return None
    
    def _row_to_book(self, row: sqlite3.Row) -> Book:
        """
        将数据库行转换为Book对象
        
        Args:
            row: 数据库行
            
        Returns:
            Book: 书籍对象
        """
        # sqlite3.Row 的 `in` 检查的是“值”，不是列名；必须用 row.keys() 判断列是否存在，
        # 否则这里恒为 None，导致每本书都现场用 pypinyin 重新生成拼音（上万本时耗时数秒）。
        columns = row.keys()
        pinyin_value = row['pinyin'] if 'pinyin' in columns else None

        # 创建基础书籍对象
        book = Book(
            path=row['path'],
            title=row['title'],
            author=row['author'],
            tags=row['tags'],
            pinyin=pinyin_value
        )
        
        # 设置格式字段
        book.format = row['format']
        
        # 设置日期字段
        book.add_date = row['add_date']
        
        # 设置文件大小字段：数据库里 file_size 可能为 0（历史数据未回填），
        # 此时保留 Book 构造时由 os.path.getsize 得到的真实大小，避免显示为空白。
        if 'file_size' in columns and row['file_size'] and row['file_size'] > 0:
            book.file_size = row['file_size']
            book.size = book.file_size  # 保持兼容性
        
        # 注意：last_read_date、reading_progress、total_pages、word_count字段
        # 现在存储在reading_history表中，不在books表中
        # 这些字段将通过其他方法从reading_history表获取
        
        # 设置拼音字段（如果存在）
        if 'pinyin' in columns:
            book.pinyin = row['pinyin'] or ""
        
        # 设置标签字段（如果存在）
        if 'tags' in columns:
            book.tags = row['tags'] or ""

        # 设置题材分类字段（旧库可能尚未回填，默认空列表）
        if 'categories' in columns:
            book.categories = [
                c.strip() for c in (row['categories'] or '').split(',') if c.strip()
            ]

        # P5.13：丛书与阅读状态（旧库缺列时由 Book 默认值兜底）
        book.series = str(row['series'] or "") if 'series' in columns else ""
        book.series_index = (
            normalize_series_index(row['series_index']) if 'series_index' in columns else 0.0
        )
        book.reading_status = (
            normalize_reading_status(row['reading_status'])
            if 'reading_status' in columns else "未读"
        )
        
        # 只有在独立字段缺失或需要补充数据时，才使用metadata字段
        if row['metadata']:
            try:
                metadata = json.loads(row['metadata'])
                
                # 仅使用metadata字段补充缺失的数据
                # 只有在独立字段为空或无效时，才使用metadata中的对应字段
                if not book.title or book.title == "未知标题":
                    book.title = metadata.get('title', book.title)
                
                if not book.author or book.author == "未知作者":
                    book.author = metadata.get('author', book.author)
                
                if not book.pinyin:
                    book.pinyin = metadata.get('pinyin', book.pinyin)
                
                if not book.tags:
                    book.tags = metadata.get('tags', book.tags)
                
                # 补充其他可能缺失的字段（阅读相关字段已迁移到reading_history表）
                # reading_progress, total_pages, word_count 等字段应从reading_history表获取
                
                # 补充章节信息（如果不存在）
                if not book.chapters and 'chapters' in metadata:
                    book.chapters = metadata.get('chapters', [])
                
                # 补充书签信息（如果不存在）
                if not book.bookmarks and 'bookmarks' in metadata:
                    book.bookmarks = metadata.get('bookmarks', [])
                    
            except (json.JSONDecodeError, KeyError, TypeError) as e:
                logger.warning(f"解析metadata字段失败，已使用独立字段: {e}")
        
        return book

    def add_bookmark(self, book_path: str, position: str, note: str = "", anchor_text: Optional[str] = None, anchor_hash: Optional[str] = None, user_id: Optional[int] = None) -> bool:
        """
        添加书签（支持锚点，可选）
        
        Args:
            book_path: 书籍路径
            position: 书签位置
            note: 书签备注
            user_id: 用户ID，如果为None则使用默认值0
            
        Returns:
            bool: 添加是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                timestamp = time.time()
                created_date = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                
                # 设置用户ID（多用户模式关闭时使用0）
                user_id_value = user_id if user_id is not None else 0
                
                # 兼容：如表结构已有锚点列则写入，否则写基础列
                cursor.execute("PRAGMA table_info(bookmarks)")
                bm_columns = [column[1] for column in cursor.fetchall()]
                if 'anchor_text' in bm_columns and 'anchor_hash' in bm_columns:
                    cursor.execute("""
                        INSERT INTO bookmarks (book_path, position, note, timestamp, created_date, anchor_text, anchor_hash, user_id)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """, (book_path, position, note, timestamp, created_date, anchor_text or "", anchor_hash or "", user_id_value))
                else:
                    cursor.execute("""
                        INSERT INTO bookmarks (book_path, position, note, timestamp, created_date, user_id)
                        VALUES (?, ?, ?, ?, ?, ?)
                    """, (book_path, position, note, timestamp, created_date, user_id_value))
                
                conn.commit()
                return cursor.lastrowid is not None
        except sqlite3.Error as e:
            logger.error(f"添加书签失败: {e}")
            return False

    def delete_bookmark(self, bookmark_id: int, user_id: Optional[int] = None) -> bool:
        """
        删除书签
        
        Args:
            bookmark_id: 书签ID
            user_id: 用户ID，如果为None则不按用户过滤
            
        Returns:
            bool: 删除是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                
                if user_id is not None and user_id > 0:
                    cursor.execute("DELETE FROM bookmarks WHERE id = ? AND user_id = ?", (bookmark_id, user_id))
                else:
                    cursor.execute("DELETE FROM bookmarks WHERE id = ?", (bookmark_id,))
                
                conn.commit()
                return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"删除书签失败: {e}")
            return False

    def get_bookmarks(self, book_path: str, user_id: Optional[int] = None) -> List[Dict[str, Any]]:
        """
        获取指定书籍的所有书签
        
        Args:
            book_path: 书籍路径
            user_id: 用户ID，如果为None则不按用户过滤
            
        Returns:
            List[Dict[str, Any]]: 书签列表
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                
                if user_id is not None and user_id > 0:
                    cursor.execute("""
                        SELECT * FROM bookmarks 
                        WHERE book_path = ? AND user_id = ?
                        ORDER BY timestamp DESC
                    """, (book_path, user_id))
                else:
                    cursor.execute("""
                        SELECT * FROM bookmarks 
                        WHERE book_path = ? 
                        ORDER BY timestamp DESC
                    """, (book_path,))
                
                rows = cursor.fetchall()
                return [dict(row) for row in rows if row]
        except sqlite3.Error as e:
            logger.error(f"获取书签失败: {e}")
            return []

    def get_all_bookmarks(self, user_id: Optional[int] = None) -> List[Dict[str, Any]]:
        """
        获取所有书签
        
        Args:
            user_id: 用户ID，如果为None则不按用户过滤
            
        Returns:
            List[Dict[str, Any]]: 书签列表
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                
                if user_id is not None and user_id > 0:
                    cursor.execute("SELECT * FROM bookmarks WHERE user_id = ? ORDER BY timestamp DESC", (user_id,))
                else:
                    cursor.execute("SELECT * FROM bookmarks ORDER BY timestamp DESC")
                
                rows = cursor.fetchall()
                return [dict(row) for row in rows if row]
        except sqlite3.Error as e:
            logger.error(f"获取所有书签失败: {e}")
            return []

    def update_bookmark_note(self, bookmark_id: int, note: str, user_id: Optional[int] = None) -> bool:
        """
        更新书签备注
        
        Args:
            bookmark_id: 书签ID
            note: 新的备注内容
            user_id: 用户ID，如果为None则不按用户过滤
            
        Returns:
            bool: 更新是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                
                if user_id is not None and user_id > 0:
                    cursor.execute("""
                        UPDATE bookmarks SET note = ? WHERE id = ? AND user_id = ?
                    """, (note, bookmark_id, user_id))
                else:
                    cursor.execute("""
                        UPDATE bookmarks SET note = ? WHERE id = ?
                    """, (note, bookmark_id))
                
                conn.commit()
                return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"更新书签备注失败: {e}")
            return False

    # 代理设置相关方法（支持多条记录）
    def save_proxy_settings(self, settings: Dict[str, Any]) -> bool:
        """
        保存代理设置（兼容旧版本，只保存一条记录）
        
        Args:
            settings: 代理设置字典
            
        Returns:
            bool: 保存是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                updated_at = datetime.now().isoformat()
                created_at = datetime.now().isoformat()
                
                # 先删除现有设置（只保留一条记录）
                cursor.execute("DELETE FROM proxy_settings")
                
                cursor.execute("""
                    INSERT INTO proxy_settings 
                    (name, enabled, type, host, port, username, password, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    settings.get("name", "默认代理"),
                    settings.get("enabled", False),
                    settings.get("type", "HTTP"),
                    settings.get("host", "127.0.0.1"),
                    settings.get("port", "7890"),
                    settings.get("username", ""),
                    settings.get("password", ""),
                    created_at,
                    updated_at
                ))
                conn.commit()
                return True
        except sqlite3.Error as e:
            logger.error(f"保存代理设置失败: {e}")
            return False

    def get_proxy_settings(self) -> Dict[str, Any]:
        """
        获取代理设置（兼容旧版本，返回第一条记录）
        
        Returns:
            Dict[str, Any]: 代理设置字典
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM proxy_settings ORDER BY id DESC LIMIT 1")
                row = cursor.fetchone()
                
                if row:
                    return {
                        "id": row["id"],
                        "name": row["name"],
                        "enabled": bool(row["enabled"]),
                        "type": row["type"],
                        "host": row["host"],
                        "port": row["port"],
                        "username": row["username"],
                        "password": row["password"],
                        "created_at": row["created_at"],
                        "updated_at": row["updated_at"]
                    }
                else:
                    # 返回默认设置
                    return {
                        "id": 0,
                        "name": "默认代理",
                        "enabled": False,
                        "type": "HTTP",
                        "host": "127.0.0.1",
                        "port": "7890",
                        "username": "",
                        "password": "",
                        "created_at": datetime.now().isoformat(),
                        "updated_at": datetime.now().isoformat()
                    }
        except sqlite3.Error as e:
            logger.error(f"获取代理设置失败: {e}")
            return {
                "id": 0,
                "name": "默认代理",
                "enabled": False,
                "type": "HTTP",
                "host": "127.0.0.1",
                "port": "7890",
                "username": "",
                "password": "",
                "created_at": datetime.now().isoformat(),
                "updated_at": datetime.now().isoformat()
            }
    
    def get_all_proxy_settings(self) -> List[Dict[str, Any]]:
        """
        获取所有代理设置
        
        Returns:
            List[Dict[str, Any]]: 代理设置列表
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM proxy_settings ORDER BY name")
                rows = cursor.fetchall()
                
                # 确保每个代理设置都有name字段
                proxy_list = []
                for row in rows:
                    proxy_data = dict(row)
                    # 如果name字段为空，设置默认值
                    if not proxy_data.get('name'):
                        proxy_data['name'] = f"代理{proxy_data.get('id', '')}"
                    proxy_list.append(proxy_data)
                
                return proxy_list
        except sqlite3.Error as e:
            logger.error(f"获取所有代理设置失败: {e}")
            return []
    
    def add_proxy_setting(self, proxy_data: Dict[str, Any]) -> bool:
        """
        添加代理设置
        
        Args:
            proxy_data: 代理设置数据
            
        Returns:
            bool: 添加是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                created_at = datetime.now().isoformat()
                updated_at = datetime.now().isoformat()
                
                cursor.execute("""
                    INSERT INTO proxy_settings 
                    (name, enabled, type, host, port, username, password, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    proxy_data.get("name", "新代理"),
                    proxy_data.get("enabled", False),
                    proxy_data.get("type", "HTTP"),
                    proxy_data.get("host", "127.0.0.1"),
                    proxy_data.get("port", "7890"),
                    proxy_data.get("username", ""),
                    proxy_data.get("password", ""),
                    created_at,
                    updated_at
                ))
                conn.commit()
                return True
        except sqlite3.Error as e:
            logger.error(f"添加代理设置失败: {e}")
            return False
    
    def update_proxy_setting(self, proxy_id: int, proxy_data: Dict[str, Any]) -> bool:
        """
        更新代理设置
        
        Args:
            proxy_id: 代理ID
            proxy_data: 代理设置数据
            
        Returns:
            bool: 更新是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                updated_at = datetime.now().isoformat()
                
                cursor.execute("""
                    UPDATE proxy_settings 
                    SET name = ?, enabled = ?, type = ?, host = ?, port = ?, 
                        username = ?, password = ?, updated_at = ?
                    WHERE id = ?
                """, (
                    proxy_data.get("name", "新代理"),
                    proxy_data.get("enabled", False),
                    proxy_data.get("type", "HTTP"),
                    proxy_data.get("host", "127.0.0.1"),
                    proxy_data.get("port", "7890"),
                    proxy_data.get("username", ""),
                    proxy_data.get("password", ""),
                    updated_at,
                    proxy_id
                ))
                conn.commit()
                return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"更新代理设置失败: {e}")
            return False
    
    def delete_proxy_setting(self, proxy_id: int) -> bool:
        """
        删除代理设置
        
        Args:
            proxy_id: 代理ID
            
        Returns:
            bool: 删除是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("DELETE FROM proxy_settings WHERE id = ?", (proxy_id,))
                conn.commit()
                return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"删除代理设置失败: {e}")
            return False
    
    def enable_proxy_setting(self, proxy_id: int) -> bool:
        """
        启用代理设置（同时禁用其他所有代理）
        
        Args:
            proxy_id: 代理ID
            
        Returns:
            bool: 操作是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                updated_at = datetime.now().isoformat()
                
                # 禁用所有代理
                cursor.execute("UPDATE proxy_settings SET enabled = 0, updated_at = ?", (updated_at,))
                
                # 启用指定代理
                cursor.execute("UPDATE proxy_settings SET enabled = 1, updated_at = ? WHERE id = ?", (updated_at, proxy_id))
                
                conn.commit()
                return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"启用代理设置失败: {e}")
            return False
    
    def get_enabled_proxy(self) -> Optional[Dict[str, Any]]:
        """
        获取当前启用的代理设置
        
        Returns:
            Optional[Dict[str, Any]]: 启用的代理设置，如果没有则返回None
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM proxy_settings WHERE enabled = 1 LIMIT 1")
                row = cursor.fetchone()
                
                if row:
                    record = dict(row)
                    # 将read_date作为last_read_date返回，保持接口兼容性
                    record['last_read_date'] = record.get('read_date')
                    return record
                return None
        except sqlite3.Error as e:
            logger.error(f"获取启用的代理设置失败: {e}")
            return None

    # 书籍网站管理相关方法
    def save_novel_site(self, site_data: Dict[str, Any]) -> bool:
        """
        保存书籍网站配置
        
        Args:
            site_data: 网站配置字典
            
        Returns:
            bool: 保存是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                now = datetime.now().isoformat()
                # 爬取头：普通(normal) / 手机(mobile)。此处内联归一化，避免核心 DB 模块依赖工具模块
                _raw_mode = str(site_data.get("crawl_header_mode") or "").strip().lower()
                crawl_header_mode = "mobile" if _raw_mode in ("mobile", "phone", "手机", "true", "yes", "on", "1") else "normal"
                # 一键爬取开关：兼容 bool / int / 字符串，统一存 0/1；
                # 同时兼容更名前外部仍传入 daily_crawl_enabled 的情况
                _raw_enabled = site_data.get(
                    "one_click_crawl_enabled",
                    site_data.get("daily_crawl_enabled", False),
                )
                one_click_crawl_enabled = 1 if str(_raw_enabled).strip().lower() in (
                    "1", "true", "yes", "on"
                ) else 0
                # 格式化重排开关：默认开启，兼容旧调用方未传该字段的情况
                format_enabled = 0 if str(site_data.get("format_enabled", True)).strip().lower() in (
                    "0", "false", "no", "off"
                ) else 1

                if "id" in site_data and site_data["id"]:
                    # 更新现有网站
                    cursor.execute("""
                        UPDATE novel_sites 
                        SET name = ?, url = ?, storage_folder = ?, proxy_enabled = ?, selectable_enabled = ?, parser = ?, tags = ?, rating = ?, book_id_example = ?, status = ?, url_pattern = ?, search_url = ?, auto_crawl_url = ?, auto_crawl_rule = ?, auto_crawl_pages = ?, auto_crawl_next_rule = ?, auto_crawl_format = ?, auto_crawl_selector = ?, crawl_header_mode = ?, one_click_crawl_enabled = ?, format_enabled = ?, updated_at = ?
                        WHERE id = ?
                    """, (
                        site_data["name"],
                        site_data["url"],
                        site_data["storage_folder"],
                        site_data["proxy_enabled"],
                        site_data.get("selectable_enabled", True),
                        site_data["parser"],
                        site_data.get("tags", ""),
                        site_data.get("rating", 2),  # 默认2星
                        site_data.get("book_id_example", ""),
                        site_data.get("status", "正常"),  # 默认状态为正常
                        site_data.get("url_pattern", ""),  # URL模式
                        site_data.get("search_url", ""),  # 搜索连接地址
                        site_data.get("auto_crawl_url", ""),  # 自动爬取页面地址
                        site_data.get("auto_crawl_rule", ""),  # 自动爬取过滤规则
                        site_data.get("auto_crawl_pages", 1),  # 自动爬取最大页数
                        site_data.get("auto_crawl_next_rule", ""),  # 自动爬取下一页规则
                        site_data.get("auto_crawl_format", ""),  # 自动爬取数据格式
                        site_data.get("auto_crawl_selector", ""),  # 自动爬取CSS选择器
                        crawl_header_mode,  # 爬取头：普通/手机
                        one_click_crawl_enabled,  # 一键爬取开关
                        format_enabled,  # 格式化重排开关
                        now,
                        site_data["id"]
                    ))
                else:
                    # 插入新网站
                    cursor.execute("""
                        INSERT INTO novel_sites 
                        (name, url, storage_folder, proxy_enabled, selectable_enabled, parser, tags, rating, book_id_example, status, url_pattern, search_url, auto_crawl_url, auto_crawl_rule, auto_crawl_pages, auto_crawl_next_rule, auto_crawl_format, auto_crawl_selector, crawl_header_mode, one_click_crawl_enabled, format_enabled, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        site_data["name"],
                        site_data["url"],
                        site_data["storage_folder"],
                        site_data["proxy_enabled"],
                        site_data.get("selectable_enabled", True),
                        site_data["parser"],
                        site_data.get("tags", ""),
                        site_data.get("rating", 2),  # 默认2星
                        site_data.get("book_id_example", ""),
                        site_data.get("status", "正常"),  # 默认状态为正常
                        site_data.get("url_pattern", ""),  # URL模式
                        site_data.get("search_url", ""),  # 搜索连接地址
                        site_data.get("auto_crawl_url", ""),  # 自动爬取页面地址
                        site_data.get("auto_crawl_rule", ""),  # 自动爬取过滤规则
                        site_data.get("auto_crawl_pages", 1),  # 自动爬取最大页数
                        site_data.get("auto_crawl_next_rule", ""),  # 自动爬取下一页规则
                        site_data.get("auto_crawl_format", ""),  # 自动爬取数据格式
                        site_data.get("auto_crawl_selector", ""),  # 自动爬取CSS选择器
                        crawl_header_mode,  # 爬取头：普通/手机
                        one_click_crawl_enabled,  # 一键爬取开关
                        format_enabled,  # 格式化重排开关
                        now,
                        now
                    ))
                
                conn.commit()
                return True
        except sqlite3.Error as e:
            logger.error(f"保存书籍网站配置失败: {e}")
            return False

    def get_novel_sites(self) -> List[Dict[str, Any]]:
        """
        获取所有书籍网站配置
        
        Returns:
            List[Dict[str, Any]]: 网站配置列表
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM novel_sites ORDER BY rating DESC, created_at")
                rows = cursor.fetchall()
                
                return [dict(row) for row in rows if row]
        except sqlite3.Error as e:
            logger.error(f"获取书籍网站配置失败: {e}")
            return []

    def get_crawled_books_count(self, site_id: int) -> int:
        """
        获取指定网站爬取成功的书籍数量
        
        Args:
            site_id: 网站ID
            
        Returns:
            int: 爬取成功的书籍数量
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT COUNT(DISTINCT novel_id) 
                    FROM crawl_history 
                    WHERE site_id = ? AND status = 'success'
                """, (site_id,))
                result = cursor.fetchone()
                return result[0] if result and result[0] is not None else 0
        except sqlite3.Error as e:
            logger.error(f"获取网站爬取书籍数量失败: {e}")
            return 0

    

    def delete_novel_site(self, site_id: int) -> bool:
        """
        删除书籍网站配置
        
        Args:
            site_id: 网站ID
            
        Returns:
            bool: 删除是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("DELETE FROM novel_sites WHERE id = ?", (site_id,))
                conn.commit()
                return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"删除书籍网站配置失败: {e}")
            return False

    def delete_novel_site_by_id(self, site_id: int) -> bool:
        """
        根据ID删除书籍网站配置（别名方法）
        
        Args:
            site_id: 网站ID
            
        Returns:
            bool: 删除是否成功
        """
        return self.delete_novel_site(site_id)

    def update_novel_site_status(self, site_id: int, status: str) -> bool:
        """
        更新书籍网站状态
        
        Args:
            site_id: 网站ID
            status: 网站状态（正常/异常）
            
        Returns:
            bool: 更新是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                now = datetime.now().isoformat()
                cursor.execute("""
                    UPDATE novel_sites 
                    SET status = ?, updated_at = ?
                    WHERE id = ?
                """, (status, now, site_id))
                conn.commit()
                return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"更新网站状态失败: {e}")
            return False
    
    def get_cms_t1_sites(self) -> List[Dict[str, Any]]:
        """
        获取所有使用CMS T1解析器的网站
        
        Returns:
            List[Dict[str, Any]]: CMS T1网站列表
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT * FROM novel_sites 
                    WHERE parser = 'cms_t1_v2' 
                    ORDER BY created_at
                """)
                rows = cursor.fetchall()
                
                return [dict(row) for row in rows if row]
        except sqlite3.Error as e:
            logger.error(f"获取CMS T1网站配置失败: {e}")
            return []
    
    def create_cms_t1_parsers(self) -> List[Dict[str, Any]]:
        """
        为所有CMS T1网站创建解析器实例
        
        Returns:
            List[Dict[str, Any]]: 包含网站信息和对应解析器的列表
        """
        from src.spiders.base_parser_v2 import BaseParser
        
        # 获取所有CMS T1网站
        cms_sites = self.get_cms_t1_sites()
        parser_sites = []
        
        for site_data in cms_sites:
            try:
                # 创建代理配置
                proxy_config = {
                    'enabled': bool(site_data.get('proxy_enabled', False)),
                    'proxy_url': ''  # 这里可以根据需要从数据库中获取代理URL
                }
                
                # 创建解析器实例
                parser = BaseParser.create_cms_t1_parser(site_data, proxy_config)
                
                parser_sites.append({
                    'site_data': site_data,
                    'parser': parser
                })
                
                logger.info(f"已为网站 {site_data.get('name')} 创建CMS T1解析器")
                
            except Exception as e:
                logger.error(f"为网站 {site_data.get('name')} 创建解析器失败: {e}")
        
        return parser_sites
    
    def get_cms_t2_sites(self) -> List[Dict[str, Any]]:
        """
        获取所有使用CMS T2解析器的网站
        
        Returns:
            List[Dict[str, Any]]: CMS T2网站列表
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT * FROM novel_sites 
                    WHERE parser IN ('cms_t2_v2', 'shiyimng_v2', 'lllhhhgroup_v2', 'lxybwcchb_v2', 'jiankangxs_v2') 
                    ORDER BY created_at
                """)
                rows = cursor.fetchall()
                
                return [dict(row) for row in rows if row]
        except sqlite3.Error as e:
            logger.error(f"获取CMS T2网站配置失败: {e}")
            return []
    
    def create_cms_t2_parsers(self) -> List[Dict[str, Any]]:
        """
        为所有CMS T2网站创建解析器实例
        
        Returns:
            List[Dict[str, Any]]: 包含网站信息和对应解析器的列表
        """
        from src.spiders.base_parser_v2 import BaseParser
        
        # 获取所有CMS T2网站
        cms_sites = self.get_cms_t2_sites()
        parser_sites = []
        
        for site_data in cms_sites:
            try:
                # 创建代理配置
                proxy_config = {
                    'enabled': bool(site_data.get('proxy_enabled', False)),
                    'proxy_url': ''  # 这里可以根据需要从数据库中获取代理URL
                }
                
                # 创建解析器实例
                parser = BaseParser.create_cms_t2_parser(site_data, proxy_config)
                
                parser_sites.append({
                    'site_data': site_data,
                    'parser': parser
                })
                
                logger.info(f"已为网站 {site_data.get('name')} 创建CMS T2解析器")
                
            except Exception as e:
                logger.error(f"为网站 {site_data.get('name')} 创建解析器失败: {e}")
        
        return parser_sites
    
    def get_cms_t3_sites(self) -> List[Dict[str, Any]]:
        """
        获取所有使用CMS T3解析器的网站
        
        Returns:
            List[Dict[str, Any]]: CMS T3网站列表
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT * FROM novel_sites 
                    WHERE parser IN ('cms_t3_v2', 'sqranjing_v2', 'auate_v2', 'fqzhufuaini_v2') 
                    ORDER BY created_at
                """)
                rows = cursor.fetchall()
                
                return [dict(row) for row in rows if row]
        except sqlite3.Error as e:
            logger.error(f"获取CMS T3网站配置失败: {e}")
            return []
    
    def create_cms_t3_parsers(self) -> List[Dict[str, Any]]:
        """
        为所有CMS T3网站创建解析器实例
        
        Returns:
            List[Dict[str, Any]]: 包含网站信息和对应解析器的列表
        """
        from src.spiders.base_parser_v2 import BaseParser
        
        # 获取所有CMS T3网站
        cms_sites = self.get_cms_t3_sites()
        parser_sites = []
        
        for site_data in cms_sites:
            try:
                # 创建代理配置
                proxy_config = {
                    'enabled': bool(site_data.get('proxy_enabled', False)),
                    'proxy_url': ''  # 这里可以根据需要从数据库中获取代理URL
                }
                
                # 创建解析器实例
                parser = BaseParser.create_cms_t3_parser(site_data, proxy_config)
                
                parser_sites.append({
                    'site_data': site_data,
                    'parser': parser
                })
                
                logger.info(f"已为网站 {site_data.get('name')} 创建CMS T3解析器")
                
            except Exception as e:
                logger.error(f"为网站 {site_data.get('name')} 创建解析器失败: {e}")
        
        return parser_sites
    
    def get_cms_t4_sites(self) -> List[Dict[str, Any]]:
        """
        获取所有使用CMS T4解析器的网站
        
        Returns:
            List[Dict[str, Any]]: CMS T4网站列表
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT * FROM novel_sites 
                    WHERE parser IN ('cms_t4_v2', 'po18_v2', '87nb_v2') 
                    ORDER BY created_at
                """)
                rows = cursor.fetchall()
                
                return [dict(row) for row in rows if row]
        except sqlite3.Error as e:
            logger.error(f"获取CMS T4网站配置失败: {e}")
            return []
    
    def create_cms_t4_parsers(self) -> List[Dict[str, Any]]:
        """
        为所有CMS T4网站创建解析器实例
        
        Returns:
            List[Dict[str, Any]]: 包含网站信息和对应解析器的列表
        """
        from src.spiders.base_parser_v2 import BaseParser
        
        # 获取所有CMS T4网站
        cms_sites = self.get_cms_t4_sites()
        parser_sites = []
        
        for site_data in cms_sites:
            try:
                # 创建代理配置
                proxy_config = {
                    'enabled': bool(site_data.get('proxy_enabled', False)),
                    'proxy_url': ''  # 这里可以根据需要从数据库中获取代理URL
                }
                
                # 创建解析器实例
                parser = BaseParser.create_cms_t4_parser(site_data, proxy_config)
                
                parser_sites.append({
                    'site_data': site_data,
                    'parser': parser
                })
                
                logger.info(f"已为网站 {site_data.get('name')} 创建CMS T4解析器")
                
            except Exception as e:
                logger.error(f"为网站 {site_data.get('name')} 创建解析器失败: {e}")
        
        return parser_sites
    
    def get_cms_t5_sites(self) -> List[Dict[str, Any]]:
        """
        获取所有使用CMS T5解析器的网站
        
        Returns:
            List[Dict[str, Any]]: CMS T5网站列表
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT * FROM novel_sites 
                    WHERE parser IN ('cms_t5_v2', 'aaanovel_v2', 'xxxnovel_v2', 'hhhbook_v2', 'springnovel_v2', 'thousandnovel_v2', 'dfjstory_v2') 
                    ORDER BY created_at
                """)
                rows = cursor.fetchall()
                
                return [dict(row) for row in rows if row]
        except sqlite3.Error as e:
            logger.error(f"获取CMS T5网站配置失败: {e}")
            return []
    
    def create_cms_t5_parsers(self) -> List[Dict[str, Any]]:
        """
        为所有CMS T5网站创建解析器实例
        
        Returns:
            List[Dict[str, Any]]: 包含网站信息和对应解析器的列表
        """
        from src.spiders.base_parser_v2 import BaseParser
        
        # 获取所有CMS T5网站
        cms_sites = self.get_cms_t5_sites()
        parser_sites = []
        
        for site_data in cms_sites:
            try:
                # 创建代理配置
                proxy_config = {
                    'enabled': bool(site_data.get('proxy_enabled', False)),
                    'proxy_url': ''  # 这里可以根据需要从数据库中获取代理URL
                }
                
                # 创建解析器实例
                parser = BaseParser.create_cms_t5_parser(site_data, proxy_config)
                
                parser_sites.append({
                    'site_data': site_data,
                    'parser': parser
                })
                
                logger.info(f"已为网站 {site_data.get('name')} 创建CMS T5解析器")
                
            except Exception as e:
                logger.error(f"为网站 {site_data.get('name')} 创建解析器失败: {e}")
        
        return parser_sites
    
    def get_cms_t6_sites(self) -> List[Dict[str, Any]]:
        """
        获取所有使用CMS T6解析器的网站
        
        Returns:
            List[Dict[str, Any]]: CMS T6网站列表
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT * FROM novel_sites 
                    WHERE parser = 'cms_t6_v2' 
                    ORDER BY created_at
                """)
                rows = cursor.fetchall()
                
                return [dict(row) for row in rows if row]
        except sqlite3.Error as e:
            logger.error(f"获取CMS T6网站配置失败: {e}")
            return []
    
    def create_cms_t6_parsers(self) -> List[Dict[str, Any]]:
        """
        为所有CMS T6网站创建解析器实例
        
        Returns:
            List[Dict[str, Any]]: 包含网站信息和对应解析器的列表
        """
        from src.spiders.base_parser_v2 import BaseParser
        
        # 获取所有CMS T6网站
        cms_sites = self.get_cms_t6_sites()
        parser_sites = []
        
        for site_data in cms_sites:
            try:
                # 创建代理配置
                proxy_config = {
                    'enabled': bool(site_data.get('proxy_enabled', False)),
                    'proxy_url': ''  # 这里可以根据需要从数据库中获取代理URL
                }
                
                # 创建解析器实例
                parser = BaseParser.create_cms_t6_parser(site_data, proxy_config)
                
                parser_sites.append({
                    'site_data': site_data,
                    'parser': parser
                })
                
                logger.info(f"已为网站 {site_data.get('name')} 创建CMS T6解析器")
                
            except Exception as e:
                logger.error(f"为网站 {site_data.get('name')} 创建解析器失败: {e}")
        
        return parser_sites
    
    def check_site_availability(self, site_url: str, timeout: int = 10) -> Dict[str, Any]:
        """
        检测网站是否可以正常访问
        
        Args:
            site_url: 网站URL
            timeout: 请求超时时间（秒）
            
        Returns:
            Dict[str, Any]: 检测结果，包含status（正常/异常）、response_time（响应时间）和message（详细信息）
        """
        result = {
            "status": "异常",
            "response_time": 0,
            "message": ""
        }
        
        try:
            # 确保URL格式正确
            if not site_url.startswith(("http://", "https://")):
                site_url = "https://" + site_url
            
            start_time = time.time()
            response_time = 0
            
            # 使用HEAD请求减少数据传输，只检查是否可达
            try:
                response = requests.head(site_url, timeout=timeout, allow_redirects=True)
                response_time = round((time.time() - start_time) * 1000)  # 毫秒
                
                # 修正状态判断逻辑：403也表示网站可访问，只是权限问题
                if 200 <= response.status_code < 400 or response.status_code == 403:
                    result["status"] = "正常"
                    status_desc = "正常" if response.status_code != 403 else "正常(需权限)"
                    result["message"] = f"网站响应{status_desc}，状态码: {response.status_code}，响应时间: {response_time}ms"
                else:
                    result["message"] = f"网站响应异常，状态码: {response.status_code}，响应时间: {response_time}ms"
            except requests.exceptions.RequestException:
                # 如果HEAD请求失败，尝试GET请求（有些网站不支持HEAD）
                try:
                    response = requests.get(site_url, timeout=timeout, stream=True, allow_redirects=True)
                    response_time = round((time.time() - start_time) * 1000)  # 毫秒
                    
                    # 修正状态判断逻辑：403也表示网站可访问，只是权限问题
                    if 200 <= response.status_code < 400 or response.status_code == 403:
                        result["status"] = "正常"
                        status_desc = "正常" if response.status_code != 403 else "正常(需权限)"
                        result["message"] = f"网站响应{status_desc}，状态码: {response.status_code}，响应时间: {response_time}ms"
                    else:
                        result["message"] = f"网站响应异常，状态码: {response.status_code}，响应时间: {response_time}ms"
                except requests.exceptions.Timeout:
                    result["message"] = f"网站访问超时（{timeout}秒）"
                except requests.exceptions.ConnectionError:
                    result["message"] = "无法连接到网站，可能是域名不存在或服务器不可达"
                except requests.exceptions.RequestException as e:
                    result["message"] = f"访问网站时发生错误: {str(e)}"
            
            result["response_time"] = response_time
            
        except Exception as e:
            logger.error(f"检测网站状态失败: {e}")
            result["message"] = f"检测过程中发生错误: {str(e)}"
        
        return result
    
    def get_novel_site_by_id(self, site_id: int) -> Optional[Dict[str, Any]]:
        """
        根据ID获取书籍网站配置
        
        Args:
            site_id: 网站ID
            
        Returns:
            Optional[Dict[str, Any]]: 网站配置字典，如果不存在则返回None
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM novel_sites WHERE id = ?", (site_id,))
                row = cursor.fetchone()
                
                if row:
                    record = dict(row)
                    # 将read_date作为last_read_date返回，保持接口兼容性
                    record['last_read_date'] = record.get('read_date')
                    return record
                return None
        except sqlite3.Error as e:
            logger.error(f"根据ID获取书籍网站配置失败: {e}")
            return None

    # 爬取历史记录相关方法
    def set_error_classifier(self, classifier: CrawlErrorClassifier) -> None:
        """注入失败错误码分类器（P3.13，便于测试与规则替换）。"""
        self._error_classifier = classifier

    def set_crawl_serial_mode(
        self, history_id: int, enabled: bool, *, now: Optional[str] = None
    ) -> bool:
        """P3.17：手动覆盖爬取历史的连载状态（单一写入出口）。

        同时同步 ``book_type``，避免 UI 两处各写一遍字段；不改动章节游标，
        由 ``_incremental_crawl`` 依 ``last_chapter_url`` 决定全量或增量。
        """
        return self.update_crawl_history_full(
            history_id,
            **serial_mode_update_fields(
                bool(enabled), now=now or datetime.now().isoformat()
            ),
        )

    def resolve_crawl_error_code(self, error_code: Any = None, **kwargs: Any) -> str:
        """失败记录 ``error_code`` 的单一决策出口，保证返回非空值。"""
        return self._error_classifier.resolve(error_code, **kwargs)

    @property
    def retry_policy(self) -> RetryPolicy:
        """重试策略（懒加载，可被 ``set_retry_policy`` 注入替换）。"""
        if self._retry_policy is None:
            self._retry_policy = load_retry_policy()
        return self._retry_policy

    def set_retry_policy(self, policy: RetryPolicy) -> None:
        """注入重试策略（P3.14，便于测试与自定义退避）。"""
        self._retry_policy = policy

    def get_crawl_retry_state(self, site_id: int, novel_id: str) -> Dict[str, Any]:
        """P3.14：读取 ``(site_id, novel_id)`` 最近一条历史的重试状态。

        以持久化的 ``attempt`` / ``next_retry_at`` 列为单一真源：成功或无历史
        时归零；旧库该两列为空时同样视为尚未失败，首次重试后自动纳入退避。
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT status, attempt, next_retry_at FROM crawl_history
                    WHERE site_id = ? AND novel_id = ?
                    ORDER BY crawl_time DESC, id DESC
                    LIMIT 1
                """, (site_id, novel_id))
                row = cursor.fetchone()
            if row is None or row["status"] != "failed":
                return {"attempt": 0, "next_retry_at": None}
            return {
                "attempt": int(row["attempt"] or 0),
                "next_retry_at": row["next_retry_at"],
            }
        except (sqlite3.Error, TypeError, ValueError) as exc:
            logger.error(f"获取爬取重试状态失败: {exc}")
            return {"attempt": 0, "next_retry_at": None}

    def add_crawl_history(self, site_id: int, novel_id: str, novel_title: str,
                         status: str, file_path: Optional[str] = None,
                         error_message: Optional[str] = None,
                         book_type: str = '短篇',
                         chapter_count: int = 0,
                         last_chapter_index: int = -1,
                         last_chapter_title: str = '',
                         last_chapter_url: str = '',
                         content_hash: str = '',
                         serial_mode: bool = False,
                         file_size: Optional[int] = None,
                         error_code: Optional[str] = None,
                         attempt: Optional[int] = None,
                         next_retry_at: Optional[str] = None) -> bool:
        """
        添加爬取历史记录（支持增量爬取字段）

        Args:
            site_id: 网站ID
            novel_id: 小说ID
            novel_title: 小说标题
            status: 爬取状态（success/failed）
            file_path: 文件路径（成功时）
            error_message: 错误信息（失败时）
            book_type: 书籍类型（短篇/多章节）
            chapter_count: 章节数量
            last_chapter_index: 最后章节索引
            last_chapter_title: 最后章节标题
            last_chapter_url: 最后章节URL
            content_hash: 内容哈希
            serial_mode: 是否连载模式
            file_size: 文件大小（字节）；缺省时成功记录自动从文件读取（P3.3）
            error_code: 失败错误码；缺省时由公共分类器按错误信息推断（P3.13）
            attempt: 连续失败次数；缺省时按最近一条历史自动递增（P3.14）
            next_retry_at: 下次可重试时间；缺省时按指数退避策略计算（P3.14）

        Returns:
            bool: 添加是否成功
        """
        try:
            # 生成书名拼音
            pinyin_text = convert_to_pinyin(novel_title) if novel_title else ""

            resolved_size = int(file_size or 0)
            if resolved_size <= 0 and status == 'success' and file_path:
                try:
                    resolved_size = os.path.getsize(os.path.expanduser(file_path))
                except OSError:
                    resolved_size = 0

            now = datetime.now()
            # P3.13：失败记录的错误码由单一出口兜底，调用方即使不传也不会留空
            resolved_error_code = ''
            # P3.14：失败时按 attempt 计算指数退避时间；成功时把重试状态归零
            resolved_attempt = 0
            resolved_next_retry_at: Optional[str] = None
            if status == 'failed':
                resolved_error_code = self.resolve_crawl_error_code(
                    error_code, error_message=error_message or ""
                )
                resolved_attempt = (
                    int(attempt) if attempt is not None
                    else self.get_crawl_retry_state(site_id, novel_id)["attempt"] + 1
                )
                resolved_next_retry_at = (
                    next_retry_at if next_retry_at is not None
                    else self.retry_policy.next_retry_at(resolved_attempt, now=now)
                )

            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                crawl_time = now.isoformat()

                cursor.execute("""
                    INSERT INTO crawl_history
                    (site_id, novel_id, novel_title, crawl_time, status, file_path, error_message,
                     book_type, chapter_count, last_chapter_index, last_chapter_title, last_chapter_url,
                     content_hash, serial_mode, first_crawl_time, last_update_time, pinyin, file_size,
                     error_code, attempt, next_retry_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    site_id,
                    novel_id,
                    novel_title,
                    crawl_time,
                    status,
                    file_path,
                    error_message,
                    book_type,
                    chapter_count,
                    last_chapter_index,
                    last_chapter_title,
                    last_chapter_url,
                    content_hash,
                    1 if serial_mode else 0,
                    crawl_time if status == 'success' else None,
                    crawl_time if status == 'success' else None,
                    pinyin_text,
                    resolved_size,
                    resolved_error_code,
                    resolved_attempt,
                    resolved_next_retry_at
                ))
                conn.commit()

                # 爬取成功时登记到「已爬取书籍ID」账本（只增不减，供自动爬取增量判断）
                if status == 'success':
                    self._record_crawled_novel_id(site_id, novel_id, novel_title)

                return True
        except sqlite3.Error as e:
            logger.error(f"添加爬取历史记录失败: {e}")
            return False

    def record_crawled_novel_ids(self, site_id: int, sources: List[Dict[str, Any]]) -> int:
        """
        批量把书籍ID登记到账本（已存在则只刷新时间）

        用于爬取历史记录即将被删除的场景（合并源清理、批量删除等）：
        先把ID记进账本，之后自动爬取的增量判断才不会把它们当成"没爬过"。

        Args:
            site_id: 网站ID
            sources: 每项需含 novel_id，可选 novel_title

        Returns:
            int: 成功登记的条数
        """
        if not site_id or not sources:
            return 0

        now = datetime.now().isoformat()
        registered = 0
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                for src in self._expand_merge_sources(cursor, site_id, sources):
                    novel_id = src['novel_id']
                    cursor.execute("""
                        INSERT INTO crawled_novel_ids (site_id, novel_id, novel_title, first_crawl_time, last_crawl_time)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(site_id, novel_id) DO UPDATE SET
                            last_crawl_time = excluded.last_crawl_time,
                            novel_title = CASE
                                WHEN excluded.novel_title <> '' THEN excluded.novel_title
                                ELSE crawled_novel_ids.novel_title END
                    """, (site_id, novel_id, str(src.get('novel_title') or '').strip(), now, now))
                    registered += 1
                conn.commit()
        except sqlite3.Error as e:
            logger.error(f"批量登记已爬取书籍ID失败: {e}")
        return registered

    def unregister_crawled_novel_ids(self, site_id: int, novel_ids: List[str]) -> int:
        """
        从账本中移除指定的书籍ID（让它们下次能被重新爬取）

        同时清理「合并溯源」表里的对应记录：只删账本的话，增量判断
        仍会被溯源表兜底判定为"已爬取"，取消标记就形同无效。

        Args:
            site_id: 网站ID
            novel_ids: 要移除的书籍ID列表

        Returns:
            int: 实际移除的条数
        """
        if not site_id or not novel_ids:
            return 0

        clean_ids = [str(nid).strip() for nid in novel_ids if str(nid or '').strip()]
        if not clean_ids:
            return 0

        removed = 0
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                chunk_size = 500
                for i in range(0, len(clean_ids), chunk_size):
                    chunk = clean_ids[i:i + chunk_size]
                    placeholders = ','.join('?' * len(chunk))
                    cursor.execute(
                        f"DELETE FROM crawled_novel_ids WHERE site_id = ? AND novel_id IN ({placeholders})",
                        [site_id] + chunk
                    )
                    removed += cursor.rowcount
                    cursor.execute(
                        f"DELETE FROM merged_book_sources WHERE site_id = ? AND novel_id IN ({placeholders})",
                        [site_id] + chunk
                    )
                conn.commit()
        except sqlite3.Error as e:
            logger.error(f"移除已爬取书籍ID失败: {e}")
        return removed

    def _record_crawled_novel_id(self, site_id: int, novel_id: str, novel_title: str = '') -> bool:
        """
        把成功爬取的书籍ID登记到账本（已存在则只刷新时间）

        Args:
            site_id: 网站ID
            novel_id: 书籍ID
            novel_title: 书籍标题

        Returns:
            bool: 登记是否成功
        """
        # 合并生成的占位ID（merged_xxx）不是真实书籍ID，不登记
        if not novel_id or str(novel_id).startswith('merged_'):
            return False
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                now = datetime.now().isoformat()
                cursor.execute("""
                    INSERT INTO crawled_novel_ids (site_id, novel_id, novel_title, first_crawl_time, last_crawl_time)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(site_id, novel_id) DO UPDATE SET
                        last_crawl_time = excluded.last_crawl_time,
                        novel_title = CASE
                            WHEN excluded.novel_title <> '' THEN excluded.novel_title
                            ELSE crawled_novel_ids.novel_title END
                """, (site_id, str(novel_id), novel_title or '', now, now))
                conn.commit()
                return True
        except sqlite3.Error as e:
            logger.error(f"登记已爬取书籍ID失败: {e}")
            return False

    def filter_crawled_novel_ids(self, site_id: int, novel_ids: List[str]) -> List[str]:
        """
        筛选出账本中已记录为「已爬取」的书籍ID

        Args:
            site_id: 网站ID
            novel_ids: 待判断的书籍ID列表

        Returns:
            List[str]: 已爬取过的书籍ID列表
        """
        if not novel_ids:
            return []
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                crawled: set = set()
                # 分批查询，避免 SQL 变量数量超限
                chunk_size = 500
                for i in range(0, len(novel_ids), chunk_size):
                    chunk = novel_ids[i:i + chunk_size]
                    placeholders = ','.join('?' * len(chunk))
                    # 账本 + 合并溯源表一起查：后者用于账本被清空后仍能判断
                    cursor.execute(
                        f"SELECT novel_id FROM crawled_novel_ids WHERE site_id = ? AND novel_id IN ({placeholders}) "
                        f"UNION "
                        f"SELECT novel_id FROM merged_book_sources WHERE site_id = ? AND novel_id IN ({placeholders})",
                        [site_id] + list(chunk) + [site_id] + list(chunk)
                    )
                    crawled.update(row[0] for row in cursor.fetchall())
                return list(crawled)
        except sqlite3.Error as e:
            logger.error(f"查询已爬取书籍ID失败: {e}")
            return []

    def filter_recrawl_novel_ids(self, site_id: int, novel_ids: List[str]) -> List[str]:
        """筛出应跳过重爬的ID：账本/合并溯源已记录，且不是需要增量更新的连载。

        合并会删除源文件和源爬取历史，仅靠文件或历史判断会把已合并的书当成新书。
        这里统一按账本 + 合并溯源判断，连载书仍放行以便增量更新。
        """
        crawled = self.filter_crawled_novel_ids(site_id, novel_ids)
        if not crawled:
            return []
        crawled_set = set(crawled)
        skipped: List[str] = []
        for novel_id in novel_ids:
            if novel_id not in crawled_set:
                continue
            last_successful = self.get_last_successful_crawl(site_id, novel_id)
            if last_successful and last_successful.get('serial_mode'):
                continue
            skipped.append(novel_id)
        return skipped

    def get_crawled_novel_id_count(self, site_id: int) -> int:
        """获取某站点账本中已记录的书籍ID数量"""
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT COUNT(*) FROM crawled_novel_ids WHERE site_id = ?", (site_id,))
                return cursor.fetchone()[0] or 0
        except sqlite3.Error as e:
            logger.error(f"统计已爬取书籍ID失败: {e}")
            return 0

    def clear_crawled_novel_ids(self, site_id: int) -> int:
        """
        清除某站点的已爬取书籍ID账本（用于整站重新爬取）

        Args:
            site_id: 网站ID

        Returns:
            int: 被清除的记录数
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT COUNT(*) FROM crawled_novel_ids WHERE site_id = ?", (site_id,))
                count = cursor.fetchone()[0] or 0
                cursor.execute("DELETE FROM crawled_novel_ids WHERE site_id = ?", (site_id,))
                conn.commit()
                logger.info(f"已清除站点 {site_id} 的 {count} 条已爬取书籍ID记录")
                return count
        except sqlite3.Error as e:
            logger.error(f"清除已爬取书籍ID失败: {e}")
            return 0

    def get_crawl_history_by_file_path(self, file_path: str) -> List[Dict[str, Any]]:
        """
        按文件路径反查爬取历史记录（书库合并模式用于从书籍恢复来源站点与 novel_id）。

        书库书籍本身不保存来源站点信息，但其文件路径与爬取历史记录的 file_path
        一致（爬虫直接存入书库分层目录，重命名/整理/迁移时也会同步更新该字段）。
        优先精确匹配绝对路径，失败则按文件名兜底匹配。

        Args:
            file_path: 书籍文件路径

        Returns:
            List[Dict[str, Any]]: 匹配到的爬取历史记录（按爬取时间倒序）
        """
        try:
            norm = os.path.abspath(file_path) if file_path else ""
            base = os.path.basename(norm) if norm else ""
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                rows: List[Dict[str, Any]] = []
                if norm:
                    cursor.execute(
                        "SELECT * FROM crawl_history WHERE file_path = ? ORDER BY crawl_time DESC",
                        (norm,),
                    )
                    rows = [dict(r) for r in cursor.fetchall()]
                if not rows and base:
                    cursor.execute(
                        "SELECT * FROM crawl_history WHERE file_path LIKE ? ORDER BY crawl_time DESC",
                        (f"%{base}",),
                    )
                    rows = [dict(r) for r in cursor.fetchall()]
                return rows
        except sqlite3.Error as e:
            logger.error(f"按文件路径反查爬取历史记录失败: {e}")
            return []

    def get_crawl_history_source_map(self, paths: List[str]) -> Dict[str, Dict[str, Any]]:
        """
        批量反查：给定一组文件路径，返回 绝对路径 -> {site_id, novel_id}。

        书库模式下书籍本身不保存来源信息，其 group 记录的 novel_id 为文件路径占位，
        需批量从 crawl_history 还原真实来源站点与小说ID（供复制ID、爬取、补足缺失章节、搜索等使用）。
        优先精确匹配绝对路径，失败按文件名兜底；同一路径多条记录优先取 success。

        Args:
            paths: 书籍文件路径列表

        Returns:
            Dict[str, Dict[str, Any]]: key 为输入路径的 abspath，value 含 site_id/novel_id
        """
        result: Dict[str, Dict[str, Any]] = {}
        if not paths:
            return result
        try:
            norm_paths = [os.path.abspath(p) for p in paths if p]
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT file_path, site_id, novel_id, status FROM crawl_history WHERE file_path <> ''"
                )
                exact: Dict[str, Dict[str, Any]] = {}
                by_base: Dict[str, Dict[str, Any]] = {}
                for r in cursor.fetchall():
                    fp = r["file_path"] or ""
                    rec = {"site_id": r["site_id"], "novel_id": r["novel_id"], "status": r["status"]}
                    norm = os.path.abspath(fp) if fp else ""
                    if norm:
                        if norm not in exact or (
                            rec["status"] == "success" and exact[norm]["status"] != "success"
                        ):
                            exact[norm] = rec
                    base = os.path.basename(norm) if norm else ""
                    if base:
                        key = normalize_match_text(base)
                        if key not in by_base or (
                            rec["status"] == "success" and by_base[key]["status"] != "success"
                        ):
                            by_base[key] = rec
            for p in norm_paths:
                rec = exact.get(p)
                if not rec:
                    rec = by_base.get(normalize_match_text(os.path.basename(p)))
                if rec:
                    result[p] = {"site_id": rec["site_id"], "novel_id": rec["novel_id"]}
        except sqlite3.Error as e:
            logger.error(f"批量反查爬取历史来源失败: {e}")
        return result

    def get_crawl_history_by_site(self, site_id: int, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """
        获取指定网站的爬取历史记录
        
        Args:
            site_id: 网站ID
            limit: 可选，返回的记录数量限制，如果为None则返回所有记录
            
        Returns:
            List[Dict[str, Any]]: 爬取历史记录列表
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                query = """
                    SELECT * FROM crawl_history 
                    WHERE site_id = ? 
                    ORDER BY crawl_time DESC
                """
                params = [site_id]
                if limit is not None:
                    query += " LIMIT ?"
                    params.append(limit)
                cursor.execute(query, params)
                rows = cursor.fetchall()
                return [dict(row) for row in rows if row]
        except sqlite3.Error as e:
            logger.error(f"获取爬取历史记录失败: {e}")
            return []

    def get_crawl_history_count(
        self,
        site_id: int,
        filters: Optional[Dict[str, Any]] = None,
        sort: str = "",
    ) -> int:
        """按与分页查询完全相同的条件统计总数（N3 / P3.1）。"""
        query = CrawlHistoryQuery(site_id, dict(filters or {}), sort)
        try:
            with sqlite3.connect(self.db_path) as conn:
                register_crawl_history_match_functions(conn)
                row = conn.execute(query.count_sql(), query.params).fetchone()
                return int(row[0]) if row else 0
        except sqlite3.Error as e:
            logger.error(f"统计爬取历史记录失败: {e}")
            return 0

    def get_crawl_history_paged(
        self,
        site_id: int,
        offset: int,
        limit: int,
        filters: Optional[Dict[str, Any]] = None,
        sort: str = "",
    ) -> List[Dict[str, Any]]:
        """服务端分页读取爬取历史（N3 / P3.2）；稳定排序保证翻页无重复无遗漏。"""
        query = CrawlHistoryQuery(site_id, dict(filters or {}), sort)
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                register_crawl_history_match_functions(conn)
                rows = conn.execute(
                    query.paged_sql(), query.paged_params(limit, offset)
                ).fetchall()
                return [dict(row) for row in rows]
        except sqlite3.Error as e:
            logger.error(f"分页读取爬取历史记录失败: {e}")
            return []

    def get_crawl_history_by_ids(self, ids: List[str]) -> List[Dict[str, Any]]:
        """按 ID 批量回查爬取历史（N3 / P3.4 跨页选中兜底）。"""
        clean = [str(value) for value in ids if str(value).isdigit()]
        if not clean:
            return []
        placeholders = ", ".join("?" for _ in clean)
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    f"SELECT * FROM crawl_history WHERE id IN ({placeholders})", clean
                ).fetchall()
                return [dict(row) for row in rows]
        except sqlite3.Error as e:
            logger.error(f"按ID批量回查爬取历史失败: {e}")
            return []

    def get_crawl_history_by_site_and_date_range(
        self,
        site_id: int,
        start_date: str,
        end_date: str,
    ) -> List[Dict[str, Any]]:
        """
        按日期范围查询指定网站的爬取历史记录，crawl_time 作为 SQL 条件。

        Args:
            site_id: 网站ID
            start_date: 起始日期，格式 YYYY-MM-DD（包含当天 00:00:00）
            end_date: 结束日期，格式 YYYY-MM-DD（包含当天 23:59:59）

        Returns:
            List[Dict[str, Any]]: 爬取历史记录列表
        """
        try:
            from datetime import datetime, timedelta
            end_next = (datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute(
                    """
                    SELECT * FROM crawl_history
                    WHERE site_id = ? AND crawl_time >= ? AND crawl_time < ?
                    ORDER BY crawl_time DESC
                    """,
                    (site_id, start_date, end_next),
                )
                rows = cursor.fetchall()
                return [dict(row) for row in rows if row]
        except sqlite3.Error as e:
            logger.error(f"按日期范围获取爬取历史记录失败: {e}")
            return []

    def get_crawl_history_by_novel_id(self, site_id: int, novel_id: str) -> List[Dict[str, Any]]:
        """
        根据小说ID获取爬取历史记录
        
        Args:
            site_id: 网站ID
            novel_id: 小说ID
            
        Returns:
            List[Dict[str, Any]]: 爬取历史记录列表
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT * FROM crawl_history 
                    WHERE site_id = ? AND novel_id = ? 
                    ORDER BY crawl_time DESC
                """, (site_id, novel_id))
                rows = cursor.fetchall()
                return [dict(row) for row in rows if row]
        except sqlite3.Error as e:
            logger.error(f"根据小说ID获取爬取历史记录失败: {e}")
            return []

    def get_crawl_history_by_date(self, site_id: int, date_str: str) -> List[Dict[str, Any]]:
        """
        获取指定网站在指定日期的爬取历史记录

        Args:
            site_id: 网站ID
            date_str: 日期字符串，格式为 "YYYY-MM-DD"

        Returns:
            List[Dict[str, Any]]: 爬取历史记录列表
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT * FROM crawl_history 
                    WHERE site_id = ? AND crawl_time LIKE ?
                    ORDER BY crawl_time DESC
                """, (site_id, f"{date_str}%"))
                rows = cursor.fetchall()
                return [dict(row) for row in rows if row]
        except sqlite3.Error as e:
            logger.error(f"按日期获取爬取历史记录失败: {e}")
            return []

    def search_crawl_history_by_title(self, site_id: int, title_pattern: str) -> List[Dict[str, Any]]:
        """
        根据标题模糊搜索爬取历史记录

        Args:
            site_id: 网站ID
            title_pattern: 标题搜索模式（会用 LIKE 匹配）

        Returns:
            List[Dict[str, Any]]: 匹配的爬取历史记录列表
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                register_sqlite_text_norm(conn)
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT * FROM crawl_history 
                    WHERE site_id = ? AND MATCH_NORM(novel_title) LIKE ? ESCAPE '\\'
                    ORDER BY crawl_time DESC
                """, (site_id, match_like_pattern(title_pattern)))
                rows = cursor.fetchall()
                return [dict(row) for row in rows if row]
        except sqlite3.Error as e:
            logger.error(f"按标题模糊搜索爬取历史记录失败: {e}")
            return []

    def check_novel_exists(self, site_id: int, novel_id: str, check_serial_mode: bool = True) -> bool:
        """
        检查小说是否已经下载过且文件存在
        
        Args:
            site_id: 网站ID
            novel_id: 小说ID
            check_serial_mode: 是否检查连载模式（True时连载书籍返回False允许更新）
            
        Returns:
            bool: 如果小说已下载且文件存在则返回True
                  如果是连载模式且check_serial_mode=True，返回False允许增量更新
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT file_path, serial_mode FROM crawl_history 
                    WHERE site_id = ? AND novel_id = ? AND status = 'success'
                    ORDER BY crawl_time DESC 
                    LIMIT 1
                """, (site_id, novel_id))
                row = cursor.fetchone()
                
                if row and row["file_path"]:
                    # 检查文件是否存在
                    file_exists = os.path.exists(row["file_path"])
                    
                    # 如果文件存在且检查连载模式
                    if file_exists and check_serial_mode:
                        # 如果是连载模式，返回False允许增量更新
                        if serial_mode_from_row(row):
                            logger.info(f"小说 {novel_id} 是连载模式，允许增量更新")
                            return False
                    
                    return file_exists
                return False
        except sqlite3.Error as e:
            logger.error(f"检查小说是否存在失败: {e}")
            return False

    def get_consecutive_failure_count(self, site_id: int, novel_id: str) -> int:
        """
        获取小说的连续失败次数
        
        Args:
            site_id: 网站ID
            novel_id: 小说ID
            
        Returns:
            int: 连续失败次数
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT status, error_message FROM crawl_history 
                    WHERE site_id = ? AND novel_id = ? 
                    ORDER BY crawl_time DESC 
                    LIMIT 10
                """, (site_id, novel_id))
                rows = cursor.fetchall()
                
                consecutive_failures = 0
                for row in rows:
                    if row["status"] == "failed":
                        # 检查是否是跳过记录，如果是则不计入连续失败次数
                        if row["error_message"] and "已跳过" in row["error_message"]:
                            # 遇到跳过记录就停止计数，避免死循环
                            break
                        consecutive_failures += 1
                    else:
                        # 遇到成功记录就停止计数
                        break
                
                return consecutive_failures
        except sqlite3.Error as e:
            logger.error(f"获取连续失败次数失败: {e}")
            return 0

    def repair_novel_title(self, site_id: int, novel_id: str, new_title: str) -> bool:
        """
        修复小说标题
        
        Args:
            site_id: 网站ID
            novel_id: 小说ID
            new_title: 新的标题
        
        Returns:
            是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                
                cursor.execute("""
                    UPDATE crawl_history
                    SET novel_title = ?
                    WHERE site_id = ? AND novel_id = ?
                """, (new_title, site_id, novel_id))
                
                updated = cursor.rowcount > 0
                if updated:
                    # 同步书库中同一本书的冗余书名
                    cursor.execute(
                        "SELECT DISTINCT file_path FROM crawl_history WHERE site_id = ? AND novel_id = ?",
                        (site_id, novel_id),
                    )
                    for (path,) in cursor.fetchall():
                        self._sync_book_title_in_transaction(cursor, path, new_title)
                
                conn.commit()
                
                if updated:
                    logger.info(f"修复小说标题成功: {novel_id} -> {new_title}")
                    return True
                else:
                    logger.warning(f"未找到需要修复的记录: site_id={site_id}, novel_id={novel_id}")
                    return False
                    
        except sqlite3.Error as e:
            logger.error(f"修复小说标题失败: {e}")
            return False

    def get_last_successful_crawl(self, site_id: int, novel_id: str) -> Optional[Dict[str, Any]]:
        """
        获取最后一次成功的爬取记录
        
        Args:
            site_id: 网站ID
            novel_id: 小说ID
        
        Returns:
            爬取记录字典，如果没有则返回None
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT * FROM crawl_history 
                    WHERE site_id = ? AND novel_id = ? AND status = 'success'
                    ORDER BY crawl_time DESC 
                    LIMIT 1
                """, (site_id, novel_id))
                row = cursor.fetchone()
                return dict(row) if row else None
        except sqlite3.Error as e:
            logger.error(f"获取最后一次成功爬取记录失败: {e}")
            return None

    def _sync_book_title_in_transaction(self, cursor: sqlite3.Cursor,
                                        file_path: str, new_title: str) -> bool:
        """在同一事务内把书名同步到书库表及同一文件关联的爬取历史记录。

        书名在 books.title 与 crawl_history.novel_title 中冗余存了两份，两表
        仅靠 file_path == books.path 弱关联；只改其中一张表会造成书库页面与
        爬取管理页面显示不同的书名。
        """
        if not file_path or file_path == 'already_exists' or not new_title:
            return False
        try:
            new_pinyin = convert_to_pinyin(new_title)
            cursor.execute("SELECT author, tags FROM books WHERE path = ?", (file_path,))
            current = cursor.fetchone()
            search_text = self._build_search_text(
                new_title,
                current[0] if current else "",
                new_pinyin,
                current[1] if current else "",
            )
            cursor.execute(
                "UPDATE books SET title = ?, pinyin = ?, search_text = ? WHERE path = ?",
                (new_title, new_pinyin, search_text, file_path),
            )
            book_updated = cursor.rowcount > 0
            cursor.execute(
                "UPDATE crawl_history SET novel_title = ? "
                "WHERE file_path = ? AND novel_title != ?",
                (new_title, file_path, new_title),
            )
            if book_updated:
                logger.info(f"书名已同步到书库: {file_path} -> {new_title}")
            return book_updated
        except sqlite3.Error as e:
            logger.warning(f"同步书名到书库失败({file_path}): {e}")
            return False

    def sync_book_title(self, file_path: str, new_title: str,
                        history_id: Optional[int] = None) -> bool:
        """按文件路径统一书库与爬取历史中的书名（不改动磁盘文件名）。

        Args:
            file_path: 书籍路径（books.path / crawl_history.file_path）
            new_title: 新书名
            history_id: 可选的爬取历史 ID，file_path 缺失时用它反查

        Returns:
            是否成功更新了书库记录
        """
        if not new_title:
            return False
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                effective_path = file_path
                if (not effective_path or effective_path == 'already_exists') and history_id is not None:
                    cursor.execute("SELECT file_path FROM crawl_history WHERE id = ?", (history_id,))
                    row = cursor.fetchone()
                    effective_path = row[0] if row else ''
                synced = self._sync_book_title_in_transaction(cursor, effective_path, new_title)
                conn.commit()
                return synced
        except sqlite3.Error as e:
            logger.error(f"同步书名失败: {e}")
            return False

    def update_crawl_history_full(self, history_id: int, **kwargs) -> bool:
        """
        更新爬取历史记录（支持所有字段）
        
        Args:
            history_id: 记录ID
            **kwargs: 要更新的字段
        
        Returns:
            是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                
                if not kwargs:
                    return False
                
                update_fields = []
                update_values = []
                
                for key, value in kwargs.items():
                    update_fields.append(f"{key} = ?")
                    update_values.append(value)
                
                update_values.append(history_id)
                
                cursor.execute(f"""
                    UPDATE crawl_history
                    SET {', '.join(update_fields)}
                    WHERE id = ?
                """, update_values)
                
                # 爬取管理改名、格式化书名、补足缺失章节后的改名都走这里，
                # 必须同时更新 books.title，否则书库页面一直显示旧书名。
                new_title = kwargs.get('novel_title')
                if new_title:
                    sync_path = kwargs.get('file_path')
                    if not sync_path:
                        cursor.execute(
                            "SELECT file_path FROM crawl_history WHERE id = ?", (history_id,)
                        )
                        path_row = cursor.fetchone()
                        sync_path = path_row[0] if path_row else ''
                    self._sync_book_title_in_transaction(cursor, sync_path, new_title)
                
                conn.commit()
                logger.info(f"更新爬取历史记录 {history_id} 成功，更新字段: {list(kwargs.keys())}")
                return True
        except sqlite3.Error as e:
            logger.error(f"更新爬取历史记录失败: {e}")
            return False

    def delete_crawl_history(self, history_id: int) -> bool:
        """
        删除爬取历史记录
        
        Args:
            history_id: 历史记录ID
            
        Returns:
            bool: 删除是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("DELETE FROM crawl_history WHERE id = ?", (history_id,))
                conn.commit()
                return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"删除爬取历史记录失败: {e}")
            return False
    
    # 书籍网站备注相关方法
    def save_novel_site_note(self, site_id: int, note_content: str) -> bool:
        """
        保存书籍网站备注
        
        Args:
            site_id: 网站ID
            note_content: 备注内容
            
        Returns:
            bool: 保存是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                now = datetime.now().isoformat()
                
                # 使用INSERT OR REPLACE来确保每个网站只有一个备注
                cursor.execute("""
                    INSERT OR REPLACE INTO novel_site_notes 
                    (site_id, note_content, created_at, updated_at)
                    VALUES (?, ?, ?, ?)
                """, (
                    site_id,
                    note_content,
                    now,
                    now
                ))
                conn.commit()
                return True
        except sqlite3.Error as e:
            logger.error(f"保存书籍网站备注失败: {e}")
            return False

    def get_novel_site_note(self, site_id: int) -> Optional[str]:
        """
        获取书籍网站备注
        
        Args:
            site_id: 网站ID
            
        Returns:
            Optional[str]: 备注内容，如果不存在则返回None
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT note_content FROM novel_site_notes 
                    WHERE site_id = ?
                """, (site_id,))
                row = cursor.fetchone()
                
                if row:
                    return row[0]
                return None
        except sqlite3.Error as e:
            logger.error(f"获取书籍网站备注失败: {e}")
            return None

    def delete_novel_site_note(self, site_id: int) -> bool:
        """
        删除书籍网站备注
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("DELETE FROM novel_site_notes WHERE site_id = ?", (site_id,))
                conn.commit()
                return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"删除书籍网站备注失败: {e}")
            return False

    # ===================== 伪用户系统 API =====================
    def _hash_password(self, password: str) -> str:
        import hashlib
        return hashlib.sha256(("newreader_salt_" + (password or "")).encode("utf-8")).hexdigest()

    def create_user(self, username: str, password: str, role: str = "user") -> Optional[int]:
        """创建用户；返回用户ID"""
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                now = datetime.now().isoformat()
                cursor.execute("""
                    INSERT INTO users (username, password_hash, role, created_at)
                    VALUES (?, ?, ?, ?)
                """, (username, self._hash_password(password), role, now))
                conn.commit()
                return cursor.lastrowid
        except sqlite3.Error as e:
            logger.error(f"创建用户失败: {e}")
            return None

    def set_user_password(self, user_id: int, new_password: str) -> bool:
        """设置用户密码"""
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("UPDATE users SET password_hash = ? WHERE id = ?", (self._hash_password(new_password), user_id))
                conn.commit()
                return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"设置用户密码失败: {e}")
            return False

    def authenticate(self, username: str, password: str) -> Optional[Dict[str, Any]]:
        """认证，成功返回用户字典"""
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM users WHERE username = ?", (username,))
                row = cursor.fetchone()
                if not row:
                    return None
                ok = (row["password_hash"] == self._hash_password(password))
                if not ok:
                    return None
                return {"id": row["id"], "username": row["username"], "role": row["role"]}
        except sqlite3.Error as e:
            logger.error(f"认证失败: {e}")
            return None

    def get_user_by_id(self, user_id: int) -> Optional[Dict[str, Any]]:
        """根据用户ID获取用户信息"""
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM users WHERE id = ?", (user_id,))
                row = cursor.fetchone()
                if not row:
                    return None
                return {"id": row["id"], "username": row["username"], "role": row["role"]}
        except sqlite3.Error as e:
            logger.error(f"获取用户信息失败: {e}")
            return None

    def set_user_permissions(self, user_id: int, perm_keys: List[str]) -> bool:
        """设置用户权限（覆盖式）"""
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("DELETE FROM user_permissions WHERE user_id = ?", (user_id,))
                for key in perm_keys:
                    cursor.execute("INSERT OR REPLACE INTO user_permissions (user_id, perm_key, allowed) VALUES (?, ?, 1)", (user_id, key))
                conn.commit()
                return True
        except sqlite3.Error as e:
            logger.error(f"设置用户权限失败: {e}")
            return False

    def _has_permission(self, perm_key: str) -> bool:
        """检查权限；超级管理拥有全部权限"""
        # 简化版本：检查当前用户是否有权限
        try:
            from src.utils.multi_user_manager import multi_user_manager
            
            # 如果多用户关闭，默认有所有权限
            if not multi_user_manager.is_multi_user_enabled():
                return True
                
            current_user = multi_user_manager.get_current_user()
            
            # 如果当前用户是超级管理员，有所有权限
            if current_user and current_user.get("role") == "super_admin":
                return True
                
            # 检查用户权限
            user_id = current_user.get("id") if current_user else 0
            role = current_user.get("role") if current_user else None
            return self.has_permission(user_id, perm_key, role)
        except Exception as e:
            logger.error(f"权限检查失败: {e}")
            return True  # 出错时默认允许
    
    def has_permission(self, user_id: Optional[int], perm_key: str, role: Optional[str] = None) -> bool:
        """检查权限；超级管理拥有全部权限"""
        try:
            if role == "superadmin" or role == "super_admin":
                return True
            # 如果user_id为None或0，表示未登录用户，默认无权限
            if not user_id:
                return False
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT allowed FROM user_permissions WHERE user_id = ? AND perm_key = ?", (user_id, perm_key))
                row = cursor.fetchone()
                return bool(row and (row[0] == 1))
        except sqlite3.Error as e:
            logger.error(f"检查权限失败: {e}")
            return False

    def get_all_permissions(self) -> List[Dict[str, Any]]:
        """
        获取所有权限的完整信息（包括key和description）
        
        Returns:
            List[Dict[str, Any]]: 权限列表，每个权限包含key和description
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute("SELECT key, description FROM permissions ORDER BY key")
                rows = cursor.fetchall()
                return [dict(row) for row in rows if row]
        except sqlite3.Error as e:
            logger.error(f"获取所有权限失败: {e}")
            return []

    def assign_book_to_user(self, user_id: int, book_path: str) -> bool:
        """将书籍标注为该用户的书籍（不用于显示，仅过滤用）"""
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("INSERT OR REPLACE INTO user_books (user_id, book_path) VALUES (?, ?)", (user_id, book_path))
                conn.commit()
                return True
        except sqlite3.Error as e:
            logger.error(f"书籍归属用户失败: {e}")
            return False

    def get_user_permissions(self, user_id: int) -> List[str]:
        """
        获取用户的权限列表
        
        Args:
            user_id: 用户ID
            
        Returns:
            List[str]: 用户拥有的权限键列表
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT perm_key FROM user_permissions 
                    WHERE user_id = ? AND allowed = 1
                """, (user_id,))
                rows = cursor.fetchall()
                return [row[0] for row in rows if row and row[0]]
        except sqlite3.Error as e:
            logger.error(f"获取用户权限失败: {e}")
            return []

    def update_bookmarks_path(self, old_path: str, new_path: str) -> bool:
        """
        更新书签表中的书籍路径引用
        
        Args:
            old_path: 原书籍路径
            new_path: 新书籍路径
            
        Returns:
            bool: 更新是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("UPDATE bookmarks SET book_path = ? WHERE book_path = ?", (new_path, old_path))
                conn.commit()
                logger.info(f"更新书签表路径引用: {old_path} -> {new_path}")
                return True
        except sqlite3.Error as e:
            logger.error(f"更新书签表路径引用失败: {e}")
            return False

    def update_crawl_history_path(self, old_path: str, new_path: str) -> bool:
        """
        更新爬取历史表中的书籍路径引用和名称
        
        Args:
            old_path: 原书籍路径
            new_path: 新书籍路径
            
        Returns:
            bool: 更新是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                # 从新路径中提取新的书籍名称（去掉目录路径和文件扩展名）
                # 文件名可能带时间戳后缀（如 _20260712_1809），剥离后仅保留书籍名称
                raw_name = os.path.splitext(os.path.basename(new_path))[0]
                new_title = FileUtils.strip_filename_timestamp(raw_name)
                
                # 更新文件路径和书籍名称
                cursor.execute("UPDATE crawl_history SET file_path = ?, novel_title = ? WHERE file_path = ?", 
                             (new_path, new_title, old_path))
                conn.commit()
                logger.info(f"更新爬取历史表路径引用和名称: {old_path} -> {new_path}, 新名称: {new_title}")
                return True
        except sqlite3.Error as e:
            logger.error(f"更新爬取历史表路径引用和名称失败: {e}")
            return False

    def update_reading_history_path(self, old_path: str, new_path: str) -> bool:
        """
        更新阅读历史表中的书籍路径引用
        
        Args:
            old_path: 原书籍路径
            new_path: 新书籍路径
            
        Returns:
            bool: 更新是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("UPDATE reading_history SET book_path = ? WHERE book_path = ?", (new_path, old_path))
                conn.commit()
                logger.info(f"更新阅读历史表路径引用: {old_path} -> {new_path}")
                return True
        except sqlite3.Error as e:
            logger.error(f"更新阅读历史表路径引用失败: {e}")
            return False

    # ===================== 书籍元数据表相关方法 =====================
    def save_book_metadata(self, book_path: str, metadata: str, user_id: Optional[int] = None) -> bool:
        """
        保存书籍元数据到新表
        
        Args:
            book_path: 书籍路径
            metadata: 元数据JSON字符串
            user_id: 用户ID，如果为None则使用默认值0
            
        Returns:
            bool: 保存是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                last_updated = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                
                # 设置用户ID（多用户模式关闭时使用0）
                user_id_value = user_id if user_id is not None else 0
                
                # 使用INSERT OR REPLACE来确保每个书籍+用户组合只有一个记录
                cursor.execute("""
                    INSERT OR REPLACE INTO book_metadata 
                    (book_path, user_id, metadata, last_updated)
                    VALUES (?, ?, ?, ?)
                """, (book_path, user_id_value, metadata, last_updated))
                
                conn.commit()
                return True
        except sqlite3.Error as e:
            logger.error(f"保存书籍元数据失败: {e}")
            return False

    def get_book_metadata(self, book_path: str, user_id: Optional[int] = None) -> Optional[str]:
        """
        获取书籍元数据
        
        Args:
            book_path: 书籍路径
            user_id: 用户ID，如果为None则使用默认值0
            
        Returns:
            Optional[str]: 元数据JSON字符串，如果不存在则返回None
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                
                # 设置用户ID（多用户模式关闭时使用0）
                user_id_value = user_id if user_id is not None else 0
                
                cursor.execute("""
                    SELECT metadata FROM book_metadata 
                    WHERE book_path = ? AND user_id = ?
                """, (book_path, user_id_value))
                
                row = cursor.fetchone()
                if row:
                    return row[0]
                return None
        except sqlite3.Error as e:
            logger.error(f"获取书籍元数据失败: {e}")
            return None

    def delete_book_metadata(self, book_path: str, user_id: Optional[int] = None) -> bool:
        """
        删除书籍元数据
        
        Args:
            book_path: 书籍路径
            user_id: 用户ID，如果为None则使用默认值0
            
        Returns:
            bool: 删除是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                
                # 设置用户ID（多用户模式关闭时使用0）
                user_id_value = user_id if user_id is not None else 0
                
                cursor.execute("""
                    DELETE FROM book_metadata 
                    WHERE book_path = ? AND user_id = ?
                """, (book_path, user_id_value))
                
                conn.commit()
                return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.error(f"删除书籍元数据失败: {e}")
            return False

    def update_book_metadata_path(self, old_path: str, new_path: str) -> bool:
        """
        更新书籍元数据表中的书籍路径引用
        
        Args:
            old_path: 原书籍路径
            new_path: 新书籍路径
            
        Returns:
            bool: 更新是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("UPDATE book_metadata SET book_path = ? WHERE book_path = ?", (new_path, old_path))
                conn.commit()
                logger.info(f"更新书籍元数据表路径引用: {old_path} -> {new_path}")
                return True
        except sqlite3.Error as e:
            logger.error(f"更新书籍元数据表路径引用失败: {e}")
            return False

    def migrate_reading_history_metadata(self) -> bool:
        """
        将现有reading_history表中的metadata迁移到新的book_metadata表
        
        Returns:
            bool: 迁移是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                
                # 获取所有有metadata的阅读记录
                cursor.execute("""
                    SELECT DISTINCT book_path, user_id, metadata 
                    FROM reading_history 
                    WHERE metadata IS NOT NULL AND metadata != ''
                """)
                
                rows = cursor.fetchall()
                migrated_count = 0
                
                for row in rows:
                    book_path, user_id, metadata = row
                    
                    # 迁移到新表
                    last_updated = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    cursor.execute("""
                        INSERT OR REPLACE INTO book_metadata 
                        (book_path, user_id, metadata, last_updated)
                        VALUES (?, ?, ?, ?)
                    """, (book_path, user_id or 0, metadata, last_updated))
                    
                    migrated_count += 1
                
                conn.commit()
                logger.info(f"成功迁移 {migrated_count} 条metadata记录到新表")
                return True
        except sqlite3.Error as e:
            logger.error(f"迁移metadata失败: {e}")
            return False

    def update_user_books_path(self, old_path: str, new_path: str) -> bool:
        """
        更新用户书籍关联表中的书籍路径引用
        
        Args:
            old_path: 原书籍路径
            new_path: 新书籍路径
            
        Returns:
            bool: 更新是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("UPDATE user_books SET book_path = ? WHERE book_path = ?", (new_path, old_path))
                conn.commit()
                logger.info(f"更新用户书籍关联表路径引用: {old_path} -> {new_path}")
                return True
        except sqlite3.Error as e:
            logger.error(f"更新用户书籍关联表路径引用失败: {e}")
            return False

    def update_vocabulary_path(self, old_path: str, new_path: str) -> bool:
        """
        更新词汇表中的书籍路径引用
        
        Args:
            old_path: 原书籍路径
            new_path: 新书籍路径
            
        Returns:
            bool: 更新是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                cursor.execute("UPDATE vocabulary SET book_id = ? WHERE book_id = ?", (new_path, old_path))
                conn.commit()
                logger.info(f"更新词汇表路径引用: {old_path} -> {new_path}")
                return True
        except sqlite3.Error as e:
            logger.error(f"更新词汇表路径引用失败: {e}")
            return False

    def update_crawl_history_status(self, site_id: int, novel_id: str, status: str, 
                                   file_path: Optional[str] = None, 
                                   novel_title: Optional[str] = None,
                                   error_message: Optional[str] = None) -> bool:
        """
        更新爬取历史记录的状态和文件路径
        
        Args:
            site_id: 网站ID
            novel_id: 小说ID
            status: 状态（success/failed）
            file_path: 文件路径（可选）
            novel_title: 小说标题（可选）
            error_message: 错误信息（可选）
            
        Returns:
            bool: 更新是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                
                # 构建更新语句
                update_fields = ["status = ?"]
                update_values = [status]
                
                if file_path:
                    update_fields.append("file_path = ?")
                    update_values.append(file_path)
                
                if novel_title:
                    update_fields.append("novel_title = ?")
                    update_values.append(novel_title)
                
                if error_message is not None:
                    update_fields.append("error_message = ?")
                    update_values.append(error_message)

                # P3.13：状态改为 failed 时同步写入非空错误码
                if status == 'failed':
                    update_fields.append("error_code = ?")
                    update_values.append(
                        self.resolve_crawl_error_code(error_message=error_message or "")
                    )
                
                # 添加更新时间
                update_fields.append("crawl_time = ?")
                update_values.append(datetime.now().isoformat())
                
                update_values.extend([site_id, novel_id])
                
                update_sql = f"""
                    UPDATE crawl_history 
                    SET {', '.join(update_fields)}
                    WHERE site_id = ? AND novel_id = ? AND id = (
                        SELECT id FROM crawl_history 
                        WHERE site_id = ? AND novel_id = ? 
                        ORDER BY crawl_time DESC 
                        LIMIT 1
                    )
                """
                
                # 需要重复参数，因为子查询中也需要
                update_values.extend([site_id, novel_id])
                cursor.execute(update_sql, update_values)
                rows_affected = cursor.rowcount
                conn.commit()
                
                logger.info(f"更新爬取历史记录状态: 网站ID={site_id}, 小说ID={novel_id}, 状态={status}, 影响行数={rows_affected}")
                if rows_affected == 0:
                    logger.warning(f"没有找到匹配的记录进行更新: site_id={site_id}, novel_id={novel_id}")
                return True
                
        except sqlite3.Error as e:
            logger.error(f"更新爬取历史记录状态失败: {e}")
            return False

    def update_crawl_history_error(self, site_id: int, novel_id: str, error_message: str) -> bool:
        """
        更新爬取历史记录的错误信息
        
        Args:
            site_id: 网站ID
            novel_id: 小说ID
            error_message: 错误信息
            
        Returns:
            bool: 更新是否成功
        """
        try:
            with sqlite3.connect(self.db_path) as conn:
                cursor = conn.cursor()
                
                # P3.13：该方法把记录改成 failed，必须同时写入非空错误码
                resolved_error_code = self.resolve_crawl_error_code(
                    error_message=error_message or ""
                )
                cursor.execute("""
                    UPDATE crawl_history 
                    SET error_message = ?, status = 'failed', error_code = ?, crawl_time = ?
                    WHERE site_id = ? AND novel_id = ?
                """, (
                    error_message, resolved_error_code,
                    datetime.now().isoformat(), site_id, novel_id,
                ))
                
                conn.commit()
                logger.info(f"更新爬取历史记录错误信息: 网站ID={site_id}, 小说ID={novel_id}")
                return True
                
        except sqlite3.Error as e:
            logger.error(f"更新爬取历史记录错误信息失败: {e}")
            return False

    def fix_empty_authors_from_crawl_history(self) -> Dict[str, Any]:
        """
        修复 bookshelf 表中作者为空的书籍，从 crawl_history 表获取作者信息
        
        Returns:
            Dict[str, Any]: 修复结果统计
                {
                    'total_empty': int,  # 作者为空的书籍总数
                    'fixed': int,  # 成功修复的数量
                    'failed': int,  # 修复失败的数量
                    'details': List[Dict]  # 详细修复记录
                }
        """
        result = {
            'total_empty': 0,
            'fixed': 0,
            'failed': 0,
            'details': []
        }
        
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                
                # 1. 查找 books 表中作者为空、空字符串、"未知"、"未知作者"等情况的书籍
                cursor.execute("""
                    SELECT b.path, b.title, b.author, c.site_id, c.novel_id, c.novel_title
                    FROM books b
                    LEFT JOIN crawl_history c ON b.path = c.file_path
                    WHERE b.author IS NULL 
                       OR b.author = '' 
                       OR b.author = '未知' 
                       OR b.author = '未知作者'
                       OR b.author LIKE '%未知%'
                       OR TRIM(b.author) = ''
                """)
                
                empty_authors = cursor.fetchall()
                result['total_empty'] = len(empty_authors)
                
                logger.info(f"找到 {result['total_empty']} 本作者为空的书籍")
                
                if result['total_empty'] == 0:
                    logger.info("没有需要修复的书籍")
                    return result
                
                # 2. 遍历每本书，从 crawl_history 获取网站信息
                for row in empty_authors:
                    book_path = row['path']
                    book_title = row['title']
                    site_id = row['site_id']
                    novel_id = row['novel_id']
                    
                    detail = {
                        'path': book_path,
                        'title': book_title,
                        'old_author': row['author'],
                        'new_author': None,
                        'status': 'failed',
                        'message': ''
                    }
                    
                    try:
                        if site_id and novel_id:
                            # 获取网站信息
                            cursor.execute("SELECT name FROM novel_sites WHERE id = ?", (site_id,))
                            site_row = cursor.fetchone()
                            
                            if site_row:
                                site_name = site_row['name']
                                
                                # 更新书籍作者为网站名称，并同步预归一化检索列
                                cursor.execute(
                                    "SELECT title, pinyin, tags FROM books WHERE path = ?",
                                    (book_path,),
                                )
                                current = cursor.fetchone() or ("", "", "")
                                cursor.execute("""
                                    UPDATE books 
                                    SET author = ?, search_text = ?
                                    WHERE path = ?
                                """, (
                                    site_name,
                                    self._build_search_text(current[0], site_name, current[1], current[2]),
                                    book_path,
                                ))
                                
                                detail['new_author'] = site_name
                                detail['status'] = 'fixed'
                                detail['message'] = f"从网站 '{site_name}' 获取作者信息"
                                result['fixed'] += 1
                                
                                logger.info(f"修复成功: {book_title} -> 作者: {site_name}")
                            else:
                                detail['message'] = f"无法找到网站 ID {site_id}"
                                result['failed'] += 1
                                logger.warning(f"修复失败: {book_title} - {detail['message']}")
                        else:
                            detail['message'] = "没有关联的 crawl_history 记录"
                            result['failed'] += 1
                            logger.warning(f"修复失败: {book_title} - {detail['message']}")
                    
                    except Exception as e:
                        detail['message'] = f"更新失败: {str(e)}"
                        result['failed'] += 1
                        logger.error(f"修复失败: {book_title} - {detail['message']}")
                    
                    result['details'].append(detail)
                
                # 提交所有更改
                conn.commit()
                
                logger.info(f"修复完成: 成功 {result['fixed']} 本，失败 {result['failed']} 本")
                
        except sqlite3.Error as e:
            logger.error(f"修复作者信息失败: {e}")
            result['message'] = str(e)
        
        return result