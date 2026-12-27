"""
书架管理器，负责管理书籍集合和相关操作
"""

import os
import csv
import io
import re

import json
from typing import Dict, List, Any, Optional, Mapping, Sequence, Set, Tuple
from datetime import datetime
from pathlib import Path

from src.core.book import Book, normalize_reading_status
from src.core.database_manager import DatabaseManager
from src.core.reading_progress_service import ReadingProgressService
from src.core.book_query import (
    BookSearchSpec,
    book_matches_tag_exact,
    filter_books as filter_books_by_spec,
    parse_search_query,
)
from src.core.recycle_bin import (
    OP_DELETE,
    OP_MERGE,
    OP_MISSING,
    get_recycle_bin,
)
from src.config.config_manager import ConfigManager
from src.config.default_config import SUPPORTED_FORMATS
from src.utils.logger import LoggerSetup

from src.utils.book_typeset import typeset_body, strip_leading_title, split_chapters
from src.utils.logger import get_logger
from src.utils.string_utils import normalize_match_text

logger = get_logger(__name__)

# P4.20：标签编辑的单一真源（纯函数，core / UI / 验证脚本共用）
TAG_EDIT_OVERWRITE = "overwrite"
TAG_EDIT_APPEND = "append"
TAG_EDIT_REMOVE = "remove"
TAG_EDIT_MODES = (TAG_EDIT_OVERWRITE, TAG_EDIT_APPEND, TAG_EDIT_REMOVE)


def normalize_tag_list(tags: Optional[Sequence[str]]) -> List[str]:
    """规整标签列表：兼容中英文逗号、去空白丢弃空项、归一去重，保留首次写法。

    与 ``parse_tag_input`` 共用同一拆分口径，避免「列表里带逗号」被当成有效标签。
    """
    result: List[str] = []
    seen: Set[str] = set()
    for raw in tags or []:
        for piece in str(raw).replace("，", ",").split(","):
            tag = piece.strip()
            if not tag:
                continue
            key = normalize_match_text(tag)
            if key in seen:
                continue
            seen.add(key)
            result.append(tag)
    return result


def parse_tag_input(value: Optional[str]) -> List[str]:
    """把逗号分隔输入解析为标签列表；支持中英文逗号，空输入返回空列表。"""
    if not value:
        return []
    return normalize_tag_list([str(value)])


def apply_tag_edit(current: str, incoming: Sequence[str], mode: str) -> str:
    """按模式计算新标签串（纯函数）：覆盖 / 追加 / 移除共用同一判定口径。"""
    if mode not in TAG_EDIT_MODES:
        raise ValueError(f"unknown tag edit mode: {mode}")
    tags = normalize_tag_list(incoming)
    if mode == TAG_EDIT_OVERWRITE:
        return ",".join(tags)
    existing = [t.strip() for t in (current or "").split(",") if t.strip()]
    if mode == TAG_EDIT_APPEND:
        keys = {normalize_match_text(t) for t in existing}
        merged = list(existing)
        for tag in tags:
            key = normalize_match_text(tag)
            if key not in keys:
                keys.add(key)
                merged.append(tag)
        return ",".join(merged)
    removed = {normalize_match_text(t) for t in tags}
    return ",".join(t for t in existing if normalize_match_text(t) not in removed)


# P4.21：元数据 CSV 导入/导出与正则改名的单一真源（纯函数，core / UI / 验证脚本共用）
METADATA_MATCH_FIELD = "path"
METADATA_EDITABLE_FIELDS = ("title", "author", "tags", "categories")
METADATA_EXPORT_FIELDS = (METADATA_MATCH_FIELD,) + METADATA_EDITABLE_FIELDS


def metadata_field_text(field: str, value: Any) -> str:
    """把 Book 字段值序列化成 CSV 单元格文本；列表/集合走逗号拼接。"""
    if value is None:
        return ""
    if isinstance(value, (list, tuple, set)):
        return ",".join(str(item).strip() for item in value if str(item).strip())
    if isinstance(value, bool):
        return "1" if value else "0"
    return str(value)


def book_metadata_row(book: Any,
                      fields: Sequence[str] = METADATA_EXPORT_FIELDS) -> Dict[str, str]:
    """从 Book 导出白名单字段；``path`` 始终保留，便于按路径回导。"""
    data = book.to_dict() if hasattr(book, "to_dict") else dict(book)
    columns = [f for f in fields if f in METADATA_EXPORT_FIELDS]
    if METADATA_MATCH_FIELD not in columns:
        columns.insert(0, METADATA_MATCH_FIELD)
    return {f: metadata_field_text(f, data.get(f, "")) for f in columns}


def metadata_rows_to_csv(rows: Sequence[Mapping[str, Any]],
                         fields: Sequence[str] = METADATA_EXPORT_FIELDS) -> str:
    """把元数据行序列化为 CSV 文本（导出与验证共用）。"""
    columns = [f for f in fields if f in METADATA_EXPORT_FIELDS]
    if METADATA_MATCH_FIELD not in columns:
        columns.insert(0, METADATA_MATCH_FIELD)
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=columns, extrasaction="ignore",
                            lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({f: metadata_field_text(f, row.get(f, "")) for f in columns})
    return buffer.getvalue()


def parse_metadata_csv(text: str,
                       fields: Sequence[str] = METADATA_EDITABLE_FIELDS) -> List[Dict[str, str]]:
    """解析 CSV：``path`` 列必填，只保留白名单字段，空 path 行丢弃。"""
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff"), newline=""))
    header = reader.fieldnames or []
    if METADATA_MATCH_FIELD not in header:
        raise ValueError(f"missing '{METADATA_MATCH_FIELD}' column")
    allowed = (set(fields) & set(METADATA_EDITABLE_FIELDS)) | {METADATA_MATCH_FIELD}
    result: List[Dict[str, str]] = []
    for raw in reader:
        path = (raw.get(METADATA_MATCH_FIELD) or "").strip()
        if not path:
            continue
        row = {METADATA_MATCH_FIELD: path}
        for field in METADATA_EDITABLE_FIELDS:
            if field in allowed and field in raw:
                row[field] = (raw.get(field) or "").strip()
        result.append(row)
    return result


def compile_rename_regex(pattern: str) -> "re.Pattern[str]":
    """编译改名正则；非法表达式抛 ``re.error``，由调用方在预览阶段捕获。"""
    return re.compile(pattern)


def regex_rename_rows(rows: Sequence[Mapping[str, Any]], pattern: str,
                      replacement: str,
                      field: str = "title") -> List[Dict[str, str]]:
    """生成按 ``path`` 匹配的改名行；非法正则/替换模板在此抛出，不产生任何写入。"""
    if field not in METADATA_EDITABLE_FIELDS:
        raise ValueError(f"unsupported rename field: {field}")
    compiled = compile_rename_regex(pattern)
    result: List[Dict[str, str]] = []
    for row in rows:
        path = str(row.get(METADATA_MATCH_FIELD, "")).strip()
        if not path:
            continue
        before = metadata_field_text(field, row.get(field, ""))
        result.append({METADATA_MATCH_FIELD: path, field: compiled.sub(replacement, before)})
    return result


@LoggerSetup.debug_log
def debug_logged(func):
    """调试日志装饰器"""
    return func

class Bookshelf:
    """书架类，管理书籍集合"""
    
    def __init__(self, data_dir: Optional[str] = None, app=None,
                 operation_log: Optional[Any] = None):
        """
        初始化书架

        Args:
            data_dir: 数据目录，如果为None则使用默认目录
            app: 应用实例，用于获取配置
            operation_log: P4.12 注入的统一批次日志（留空时用应用单例）
        """
        if data_dir is None:
            # 默认数据目录为用户主目录下的.config/new_preader/books文件夹
            self.data_dir = os.path.join(str(Path.home()), ".config", "new_preader", "books")
        else:
            # 扩展路径中的 ~ 符号为用户主目录
            self.data_dir = os.path.expanduser(data_dir)

        # 确保数据目录存在
        os.makedirs(self.data_dir, exist_ok=True)

        # 初始化数据库管理器与阅读进度维护服务（依赖注入，便于复用与测试）
        self.db_manager = DatabaseManager()
        self.reading_progress_service = ReadingProgressService(self.db_manager)
        # 当前登录用户ID（伪用户系统）
        self.current_user_id: Optional[int] = None
        # 站点名缓存（用于导入时剔除「网站名_书名」文件名前缀）
        self._site_names_cache: Optional[List[str]] = None
        self.current_user_role: str = "user"
        # 应用实例，用于获取配置
        self.app = app
        # P4.12：批次日志 DI 入口与最近一次清理缺失的 operation_id
        self.operation_log = operation_log
        self._last_operation_id: Optional[str] = None
        # P5.16：目录监听句柄（未启用时保持 None）
        self._library_watcher = None

        self.books: Dict[str, Book] = {}  # 书籍字典，键为书籍路径
        self.reading_history: List[Dict[str, Any]] = []  # 阅读历史记录
        self._reading_info_cache: Dict[str, Dict[str, Any]] = {}  # 阅读信息缓存

        # 加载书籍数据
        self._load_books()
        self._load_reading_history()
    
    def _load_books(self) -> None:
        """从数据库加载书籍数据（按当前用户过滤）- 性能优化版本"""
        try:
            self.books.clear()
            self._reading_info_cache.clear()

            # 获取配置管理器以检查多用户模式
            config_manager = getattr(self.app, 'config_manager', None) if hasattr(self, 'app') else None
            multi_user_enabled = False

            if config_manager:
                config = config_manager.get_config()
                multi_user_enabled = config.get('advanced', {}).get('multi_user_enabled', False)

            logger.info(f"当前用户类型为:{self.current_user_role}, 用户ID为:{self.current_user_id}, 多用户模式: {multi_user_enabled}")

            # 确定用户ID用于查询
            user_id = None
            if not multi_user_enabled:
                # 非多用户模式：user_id传None
                user_id = None
            elif self.current_user_role in ["superadmin", "super_admin"]:
                # 多用户模式下超级管理员：获取全部书籍
                user_id = None
            elif self.current_user_id is not None:
                # 多用户模式下普通用户：只获取自己的书籍
                user_id = self.current_user_id
            else:
                # 多用户模式下但用户ID为空：返回空列表（安全默认）
                user_id = 0  # 使用0表示无效用户

            # 使用批量查询方法获取书籍和阅读信息
            book_info_list = self.db_manager.get_all_books_with_reading_info(user_id)

            # 性能优化：Book.__init__ 已在创建时通过 os.path.exists 设置了 file_not_found 标记，
            # 这里无需再次调用 os.path.exists（避免 N 次冗余 stat 系统调用）。
            for book, reading_info in book_info_list:
                if book.path:
                    self.books[book.path] = book
                    # 缓存阅读信息
                    self._reading_info_cache[book.path] = reading_info

            logger.info(f"已加载 {len(self.books)} 本书籍（用户过滤：{self.current_user_id is not None}）")
        except Exception as e:
            logger.error(f"从数据库加载书籍数据时出错: {e}")
    
    def _load_reading_history(self) -> None:
        """从数据库加载阅读历史记录"""
        try:
            self.reading_history = self.db_manager.get_reading_history()
            logger.info(f"已加载 {len(self.reading_history)} 条阅读历史记录")
        except Exception as e:
            logger.error(f"从数据库加载阅读历史记录时出错: {e}")
    
    @debug_logged
    def save(self) -> bool:
        """
        保存书架数据到数据库
        
        Returns:
            bool: 保存是否成功
        """
        try:
            total_count = len(self.books)
            # 一次查询取回所有书的元数据，避免原来的 N+1 次 get_book() 连接与查询
            existing = {
                row["path"]: row for row in self.db_manager.get_books_minimal()
            }

            to_add: List[Book] = []
            to_update: List[Book] = []
            for book in self.books.values():
                row = existing.get(book.path)
                if row is None:
                    to_add.append(book)
                    continue
                # 只比较 books 表实际存储的字段。原实现比较的
                # reading_progress/current_page/last_read_date 属于 reading_history，
                # get_book() 查不到这些值（恒为默认 0/None），导致每次保存都全量 UPDATE。
                if (
                    row.get("title") != book.title
                    or row.get("author") != book.author
                    or row.get("tags") != (book.tags or "")
                    or (row.get("categories") or "") != ",".join(getattr(book, "categories", []))
                    or row.get("pinyin") != (book.pinyin or "")
                    or row.get("format") != book.format
                    or (row.get("file_size") or 0) != (book.file_size or 0)
                ):
                    to_update.append(book)

            if not to_add and not to_update:
                logger.debug(f"书架数据无变化，跳过保存（{total_count} 本书籍）")
                return True

            success = self.db_manager.save_books_batch(to_add, to_update, self.current_user_id)
            if success:
                logger.info(
                    f"书架数据已保存到数据库（新增 {len(to_add)} / 更新 {len(to_update)}，"
                    f"共 {total_count} 本）"
                )
            return success
        except Exception as e:
            logger.error(f"保存书架数据时出错: {e}")
            return False
    
    @staticmethod
    def _refresh_book_categories(book: Book) -> bool:
        """按书名/标签/正文摘要刷新题材分类，返回是否发生变化。"""
        try:
            from src.core.book_categories import classify_book_file
            new_categories = classify_book_file(
                book.path, title=book.title or "", tags=book.tags or ""
            )
            if set(new_categories) != set(getattr(book, "categories", []) or []):
                book.categories = new_categories
                return True
        except Exception as exc:
            logger.debug(f"识别书籍分类失败: {book.path}, 错误: {exc}")
        return False

    @debug_logged
    def add_book(self, path: str, title: Optional[str] = None, author: Optional[str] = None, tags: Optional[str] = None) -> Optional[Book]:
        """
        添加书籍
        
        Args:
            path: 书籍文件路径
            title: 书籍标题，如果为None则使用文件名
            author: 书籍作者，如果为None则为"未知作者"
            tags: 书籍标签，如果为None则为空字符串
            
        Returns:
            Optional[Book]: 添加的书籍对象，如果添加失败则返回None
        """
        try:
            # 检查文件是否已存在于书架中
            abs_path = os.path.abspath(path)
            
            # 使用数据库检查书籍是否已存在
            existing_book = self.db_manager.get_book(abs_path)
            if existing_book:
                # 增量爬取会在原文件上追加内容，借机刷新分类，避免老书永远没有分类
                if self._refresh_book_categories(existing_book):
                    self.db_manager.update_book_categories(
                        existing_book.path, existing_book.categories
                    )
                self.books[abs_path] = existing_book
                logger.warning(f"书籍已存在于书架中: {abs_path}")
                return existing_book
            
            # 未显式提供标题时，从文件名推断并剔除「网站名_」前缀
            # （爬取落盘文件名形如 网站名_书名.txt，导入时不应把网站名带进书名）
            if not title:
                title = os.path.splitext(os.path.basename(abs_path))[0]
                title = self._strip_site_prefix(title)
            
            # 创建书籍对象
            book = Book(abs_path, title, author, tags=tags)
            
            # 若为非 txt/md 且作者为空或未知，尝试解析作者（失败忽略）
            try:
                ext = os.path.splitext(abs_path)[1].lower()
                is_txt_like = ext in ('.txt', '.md')
                need_author = (not author) or (isinstance(author, str) and author.strip() in ("", "未知作者"))
                if (not is_txt_like) and need_author:
                    extracted = self._try_extract_author(abs_path, ext)
                    if extracted and isinstance(extracted, str) and extracted.strip():
                        book.author = extracted.strip()
            except Exception:
                # 静默忽略，保证导入流程不中断
                pass

            # 爬取/导入落库前完成题材分类（失败不影响书籍入库）
            self._refresh_book_categories(book)
            
            # 将书籍保存到数据库，并记录用户归属关系
            self.db_manager.add_book(book, self.current_user_id)
            # 更新内存中的书籍字典（用于向后兼容）
            self.books[abs_path] = book
            
            logger.info(f"已添加书籍到数据库: {book.title}")
            return book
        except Exception as e:
            logger.error(f"添加书籍时出错: {e}")
            return None

    def _strip_site_prefix(self, title: str) -> str:
        """剔除标题开头的「网站名_」前缀（爬取落盘文件名 网站名_书名.txt 导入时用到）。

        仅在标题确实以某个已知书籍网站名 + 下划线开头时才剥离，避免误伤正常书名。
        """
        if not title:
            return title
        if self._site_names_cache is None:
            try:
                self._site_names_cache = [
                    s.get("name", "") for s in self.db_manager.get_novel_sites()
                    if s.get("name")
                ]
            except Exception:
                self._site_names_cache = []
        for site in self._site_names_cache:
            if not site:
                continue
            # 繁体站名 / 英文大小写变体同样识别；按原站名长度截掉原串前缀
            if normalize_match_text(title).startswith(normalize_match_text(site) + "_"):
                return title[len(site) + 1:]
        return title

    @debug_logged
    def remove_book(self, path: str, delete_file: bool = False, *,
                    operation: str = OP_DELETE, reason: str = "",
                    batch_id: Optional[str] = None,
                    recycle: bool = True) -> bool:
        """
        移除书籍（统一进入回收站）。

        数据库记录、关联数据（阅读历史 / 书签 / 标签 / 元数据 / 用户归属 /
        合并溯源 / 全文索引登记）会被完整快照；``delete_file=True`` 时物理文件
        也会移入应用回收站目录，可在「回收站」中一键恢复。

        Args:
            path: 书籍文件路径
            delete_file: 是否同时把物理文件移入回收站，默认 False（只删记录）
            operation: 操作类型，用于回收站展示与按批次撤销
            reason: 附加说明，例如「重复组推荐删除」
            batch_id: 一次批量操作共用的批次 id，便于整体撤销
            recycle: 是否写入回收站（内部维护等特殊场景才传 False）

        Returns:
            bool: 是否成功移除
        """
        abs_path = os.path.abspath(path)
        in_memory = abs_path in self.books
        # 内存字典可能尚未刷新，仍以数据库记录为准
        db_book = None
        if not in_memory:
            try:
                db_book = self.db_manager.get_book(abs_path)
            except Exception:
                db_book = None
        if not in_memory and db_book is None and not os.path.exists(abs_path):
            logger.warning(f"书籍不存在于书架中: {abs_path}")
            return False

        # 删除记录（含回收站快照）与文件，全部由统一的回收站服务处理
        ok = self.db_manager.delete_book(
            abs_path,
            recycle=recycle,
            recycle_file=delete_file,
            operation=operation,
            reason=reason,
            batch_id=batch_id,
        )

        # 同步内存状态（键可能是原始路径的其它写法，一并清理）
        for key in [k for k in self.books if os.path.abspath(k) == abs_path]:
            del self.books[key]
        self.books.pop(abs_path, None)
        self._reading_info_cache.pop(abs_path, None)
        self.reading_history = [
            record for record in self.reading_history
            if record.get("path") != abs_path and record.get("book_path") != abs_path
        ]

        logger.info(f"已从数据库中移除书籍（已进回收站）: {abs_path}")
        return ok
    
    @debug_logged
    def get_book(self, path: str) -> Optional[Book]:
        """
        获取书籍
        
        Args:
            path: 书籍文件路径
            
        Returns:
            Optional[Book]: 书籍对象，如果不存在则返回None
        """
        # 首先尝试直接查找
        if path in self.books:
            return self.books[path]
        
        # 如果直接查找失败，尝试使用绝对路径查找
        abs_path = os.path.abspath(path)
        if abs_path in self.books:
            return self.books[abs_path]
        
        # 如果绝对路径也失败，尝试规范化路径后查找
        norm_path = os.path.normpath(path)
        if norm_path in self.books:
            return self.books[norm_path]
        
        # 最后尝试所有可能的路径格式
        for book_path, book in self.books.items():
            if (os.path.abspath(book_path) == abs_path or 
                os.path.normpath(book_path) == norm_path or
                book_path == path):
                return book
        
        # 内存中未命中：回退查询数据库。
        # 书籍可能在内存字典刷新之后才被加入书库（例如通过合并操作写入 books 表），
        # 此时内存字典尚未包含该书，直接返回 None 会导致 rename_book 等后续操作误判为"未找到书籍"。
        try:
            if self.db_manager and hasattr(self.db_manager, "get_book"):
                db_book = self.db_manager.get_book(path)
                if db_book is not None:
                    # 缓存到内存字典，键使用数据库记录中的真实路径，保证后续引用一致
                    self.books[db_book.path or path] = db_book
                    return db_book
        except Exception as e:
            logger.debug(f"从数据库回退查询书籍失败: {e}")
        
        return None
    
    def get_all_books(self) -> List[Book]:
        """
        获取所有书籍
        
        Returns:
            List[Book]: 书籍列表
        """
        return list(self.books.values())
    
    def search_books(
        self,
        keyword: Optional[str] = None,
        format: Optional[str] = None,
        *,
        query: Optional[str] = None,
        sort: Optional[str] = None,
        filters: Optional[Mapping[str, str]] = None,
        user_id: Optional[int] = None,
    ) -> List[Book]:
        """统一书库检索入口（N5 / P5.1）。

        旧调用 ``search_books(keyword, format)`` 保持兼容；新调用可用
        ``search_books(query=..., sort=..., filters=..., user_id=...)``，
        其中 ``filters`` 直接接 P2.23 ``FilterBar.get_filters()`` 的字典。

        数据库侧负责按用户权限粗筛（单关键词时同时下推 ``search_text LIKE``）；
        词元 AND/OR、简繁/大小写归一化、格式/作者筛选与排序统一交给
        ``src.core.book_query`` 的纯函数精筛，保证与旧书架页内存筛选语义一致。
        """
        effective_filters: Dict[str, str] = {
            str(key): "" if value is None else str(value)
            for key, value in dict(filters or {}).items()
        }
        if format and "format" not in effective_filters:
            effective_filters["format"] = str(format)
        spec = BookSearchSpec.from_filters(
            effective_filters,
            query=query if query is not None else keyword,
            sort=sort,
            user_id=user_id,
        )

        is_admin = self.current_user_role in ("superadmin", "super_admin")
        effective_user_id = (
            spec.user_id if spec.user_id is not None else self.current_user_id
        )
        tokens, _ = parse_search_query(spec.effective_query)
        # 多词元 OR/AND 不能只拿第一个词元下推，否则只命中后续词元的书会被
        # 提前过滤掉；格式统一在精筛侧按去点号比较，规避 DB 里 ".txt" 与
        # 下拉值 "txt" 两种写法造成的结果差异。
        db_keyword = tokens[0] if len(tokens) == 1 else ""
        candidates = self.db_manager.search_books_by_keyword(
            keyword=db_keyword,
            user_id=effective_user_id,
            is_admin=is_admin,
            file_format=None,
        )
        return filter_books_by_spec(candidates, spec)
    
    def filter_books_by_format(self, format_: str) -> List[Book]:
        """
        按格式筛选书籍
        
        Args:
            format_: 文件格式（如".txt", ".epub"等）
            
        Returns:
            List[Book]: 匹配的书籍列表
        """
        if not format_.startswith('.'):
            format_ = f".{format_}"
            
        return [book for book in self.books.values() if book.format == format_.lower()]
    
    def filter_books_by_tag(self, tag: str) -> List[Book]:
        """
        按标签筛选书籍
        
        Args:
            tag: 标签名称
            
        Returns:
            List[Book]: 匹配的书籍列表
        """
        return [
            book for book in self.books.values()
            if book_matches_tag_exact(book, tag)
        ]
    
    def filter_books_by_author(self, author: str) -> List[Book]:
        """
        按作者筛选书籍
        
        Args:
            author: 作者名称
            
        Returns:
            List[Book]: 匹配的书籍列表
        """
        author = author.lower()
        return [book for book in self.books.values() if author in book.author.lower()]
    
    def sort_books(self, key: str, reverse: bool = False) -> List[Book]:
        """
        排序书籍（使用内存排序，确保使用reading_history表的数据）
        
        Args:
            key: 排序键，可选值为"title", "author", "add_date", "last_read_date", "progress", "file_size"
            reverse: 是否倒序
            
        Returns:
            List[Book]: 排序后的书籍列表
        """
        # 直接使用内存排序，确保最后阅读和进度使用reading_history表的数据
        return self.get_sorted_books(key, reverse)
    
    def get_book_reading_info(self, book_path: str) -> Dict[str, Any]:
        """
        获取书籍的阅读信息（优先从缓存，备选从book_metadata表和reading_history表）

        Args:
            book_path: 书籍路径

        Returns:
            Dict[str, Any]: 阅读信息，包含last_read_date、reading_progress等
        """
        try:
            # 优先从缓存获取
            if book_path in self._reading_info_cache:
                return self._reading_info_cache[book_path]

            # 缓存未命中，查询数据库
            user_id = self.current_user_id if self.current_user_id else None

            # 首先尝试从新的book_metadata表获取阅读进度信息
            metadata_json = self.db_manager.get_book_metadata(book_path, user_id)
            if metadata_json:
                try:
                    metadata_dict = json.loads(metadata_json)
                    # 从book_metadata表获取最新的阅读进度信息
                    result = {
                        "last_read_date": metadata_dict.get('last_read_date'),
                        "reading_progress": metadata_dict.get('reading_progress', 0),
                        "total_pages": metadata_dict.get('total_pages', 0),
                        "word_count": metadata_dict.get('word_count', 0),
                        "current_page": metadata_dict.get('current_page', 0),
                        "current_position": metadata_dict.get('current_position', 0),
                        "anchor_text": metadata_dict.get('anchor_text', ''),
                        "anchor_hash": metadata_dict.get('anchor_hash', '')
                    }
                    # 缓存结果
                    self._reading_info_cache[book_path] = result
                    return result
                except (json.JSONDecodeError, KeyError) as e:
                    logger.warning(f"从book_metadata表解析阅读信息失败，回退到reading_history表: {e}")

            # 如果book_metadata表没有数据，回退到reading_history表
            latest_record = self.db_manager.get_latest_reading_record(book_path, user_id)

            if latest_record:
                result = {
                    "last_read_date": latest_record.get('last_read_date'),
                    "reading_progress": latest_record.get('reading_progress', 0),
                    "total_pages": latest_record.get('total_pages', 0),
                    "word_count": latest_record.get('word_count', 0)
                }
            else:
                # 没有阅读记录，返回默认值
                result = {
                    "last_read_date": None,
                    "reading_progress": 0,
                    "total_pages": 0,
                    "word_count": 0
                }

            # 缓存结果
            self._reading_info_cache[book_path] = result
            return result

        except Exception as e:
            logger.error(f"获取书籍阅读信息失败: {e}")
            return {
                "last_read_date": None,
                "reading_progress": 0,
                "total_pages": 0,
                "word_count": 0
            }
    
    def get_sorted_books(self, key: str = "title", reverse: bool = False) -> List[Book]:
        """
        获取排序后的书籍列表
        
        Args:
            key: 排序键，可选值为"title", "author", "add_date", "last_read_date", "progress", "file_size"
            reverse: 是否倒序
            
        Returns:
            List[Book]: 排序后的书籍列表
        """
        books = list(self.books.values())
        
        if key == "title":
            return sorted(books, key=lambda x: normalize_match_text(x.title or ''), reverse=reverse)
        elif key == "author":
            return sorted(books, key=lambda x: normalize_match_text(x.author or ''), reverse=reverse)
        elif key == "add_date":
            return sorted(books, key=lambda x: x.add_date, reverse=reverse)
        elif key == "last_read_date":
            # 从缓存的阅读信息中获取最后阅读时间进行排序（避免重复查询数据库）
            def get_book_last_read_date(book):
                reading_info = self._reading_info_cache.get(book.path, {})
                last_read_date = reading_info.get('last_read_date')
                if last_read_date:
                    return last_read_date
                # 返回一个极早的日期，确保没有阅读记录的书籍排在最后
                return datetime.min.isoformat()
            return sorted(books, key=get_book_last_read_date, reverse=reverse)
        elif key == "progress":
            # 从缓存的阅读信息中获取阅读进度进行排序（避免重复查询数据库）
            # 核心概念：阅读进度 100% 的永远在最后面，无论正序还是倒序
            # 方法：先分组，然后分别排序，最后合并
            not_completed_books = []
            completed_books = []

            for book in books:
                reading_info = self._reading_info_cache.get(book.path, {})
                progress = reading_info.get('reading_progress', 0)
                if progress >= 1.0:
                    completed_books.append(book)
                else:
                    not_completed_books.append(book)

            # 按进度分别排序
            not_completed_books.sort(key=lambda x: self._reading_info_cache.get(x.path, {}).get('reading_progress', 0), reverse=reverse)
            completed_books.sort(key=lambda x: self._reading_info_cache.get(x.path, {}).get('reading_progress', 0), reverse=reverse)

            # 合并：未完成在前，已完成在后
            return not_completed_books + completed_books
        elif key == "file_size":
            # 按文件大小排序
            return sorted(books, key=lambda x: x.file_size if hasattr(x, 'file_size') else 0, reverse=reverse)
        else:
            logger.warning(f"不支持的排序键: {key}，将使用标题排序")
            return sorted(books, key=lambda x: x.title.lower(), reverse=reverse)
    
    def get_recently_read_books(self, limit: int = 3) -> List[Book]:
        """
        获取最近阅读的书籍
        
        Args:
            limit: 返回的书籍数量
            
        Returns:
            List[Book]: 最近阅读的书籍列表
        """
        try:
            # 从reading_history表获取最近阅读的书籍路径
            user_id = self.current_user_id if self.current_user_id else None
            # 为了获取所有记录用于排序，不限制查询数量
            reading_history = self.db_manager.get_reading_history(user_id=user_id, limit=None)
            
            # 按阅读时间倒序排列
            recent_books_paths = []
            seen_paths = set()
            
            for record in reading_history:
                book_path = record.get('book_path')
                if book_path and book_path not in seen_paths:
                    recent_books_paths.append(book_path)
                    seen_paths.add(book_path)
            
            # 获取对应的书籍对象
            recent_books = []
            for path in recent_books_paths[:limit]:
                book = self.books.get(path)
                if book:
                    recent_books.append(book)
            
            return recent_books
        except Exception as e:
            logger.error(f"获取最近阅读书籍失败: {e}")
            # 如果出错，返回空列表
            return []
    
    def add_reading_record(self, book: Book, duration: int, pages_read: int = 0, reading_time: Optional[int] = None) -> None:
        """
        添加阅读记录
        
        Args:
            book: 书籍对象
            duration: 阅读时长（秒）
            pages_read: 阅读页数（可选）
            reading_time: 阅读时间（秒，可选，已弃用，使用duration参数）
        """
        # 保持向后兼容性：如果传入了reading_time，使用它，否则使用duration
        effective_duration = reading_time if reading_time is not None else duration
        
        record = {
            "path": book.path,
            "title": book.title,
            "author": book.author,
            "timestamp": datetime.now().isoformat(),
            "duration": effective_duration,
            "progress": 0.0,  # 进度现在从reading_history表获取
            "pages_read": pages_read
        }
        
        self.reading_history.append(record)
        
        # 更新书籍的阅读时间
        book.add_reading_time(effective_duration)
        
        # 保存阅读记录到数据库（支持多用户模式）
        try:
            # 获取当前用户ID（多用户模式关闭时使用0）
            user_id = self.current_user_id
            
            # 构建书籍元数据用于记录阅读进度
            book_metadata = {
                "path": book.path,
                "title": book.title,
                "author": book.author,
                "format": book.format,
                "current_page": book.current_page,
                "current_position": book.current_position,
                "reading_time": book.reading_time,
                "reading_progress": book.reading_progress,
                "total_pages": book.total_pages,
                "word_count": book.word_count
            }
            
            # 使用新的book_metadata表保存元数据
            metadata_json = json.dumps(book_metadata, ensure_ascii=False)
            self.db_manager.save_book_metadata(
                book_path=book.path,
                metadata=metadata_json,
                user_id=user_id
            )
            
            # 保存阅读记录到reading_history表（不再包含metadata字段）
            self.db_manager.add_reading_record(
                book_path=book.path,
                duration=effective_duration,
                pages_read=pages_read,
                user_id=user_id
            )
            
            logger.info(f"已保存阅读记录到数据库: {book.title}, 时长: {effective_duration}秒, 用户ID: {user_id}")
        except Exception as e:
            logger.error(f"保存阅读记录到数据库失败: {e}")
        
        # 保存书架数据
        self.save()
    
    def get_reading_history(self, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """
        获取阅读历史记录
        
        Args:
            limit: 返回的记录数量，如果为None则返回所有记录
            
        Returns:
            List[Dict[str, Any]]: 阅读历史记录列表
        """
        try:
            # 从数据库获取阅读历史记录
            user_id = self.current_user_id if self.current_user_id else None
            return self.db_manager.get_reading_history(user_id=user_id, limit=limit)
        except Exception as e:
            logger.error(f"获取阅读历史记录失败: {e}")
            return []
    
    def clear_reading_history(self, book_path: Optional[str] = None) -> int:
        """清除阅读历史记录，并同步清理数据库中的进度元数据。

        Args:
            book_path: 书籍路径，如果为 None 则清除所有记录。

        Returns:
            实际删除的 ``reading_history`` 行数。
        """
        abs_path = os.path.abspath(book_path) if book_path else None
        # 与 get_reading_history() 保持兼容：user_id=0 视为不过滤用户。
        user_id = (
            self.current_user_id
            if self.current_user_id is not None and self.current_user_id > 0
            else None
        )

        deleted = self.reading_progress_service.clear_history(abs_path, user_id)

        if abs_path is None:
            self.reading_history = []
            self._reading_info_cache.clear()
        else:
            # 兼容 DB 返回的 book_path 与早期内存结构的 path 两种键名。
            self.reading_history = [
                record
                for record in self.reading_history
                if (record.get("path") or record.get("book_path")) != abs_path
            ]
            self._reading_info_cache.pop(abs_path, None)

        self.save()
        return deleted
    
    @debug_logged
    def import_watched_files(self, file_paths: Sequence[str]) -> int:
        """P5.16：目录监听的增量导入入口。

        复用 ``Bookshelf.add_book`` 的「按路径查库」去重语义，单本失败不阻断整批；
        返回成功登记的数量，供监听回调记录。
        """
        imported = 0
        for path in file_paths:
            try:
                if self.add_book(path) is not None:
                    imported += 1
            except Exception as exc:
                logger.warning(f"监听目录导入失败 {path}: {exc}")
        return imported

    def start_library_watcher(self, *, config: Optional[Dict[str, Any]] = None,
                              importer: Optional[Any] = None,
                              use_watchdog: bool = True):
        """P5.16：按 ``library.watch_folders`` 启动目录监听，返回 watcher 或 None。

        ``config`` / ``importer`` 均可注入以便复用与测试；默认从全局配置读取，
        导入走 ``import_watched_files``，不另写一套扫描逻辑。
        """
        from src.core.library_watcher import LibraryFolderWatcher

        if config is None:
            config = ConfigManager.get_instance().get_config()
        settings = dict(config.get("library", {}) or {})
        folders = [str(f) for f in (settings.get("watch_folders") or []) if str(f).strip()]
        if not settings.get("watch_enabled", False) or not folders:
            return None
        try:
            interval = max(0.1, float(settings.get("watch_poll_interval", 5.0)))
        except (TypeError, ValueError):
            interval = 5.0
        watcher = LibraryFolderWatcher(
            folders,
            importer or self.import_watched_files,
            poll_interval=interval,
            use_watchdog=use_watchdog,
        )
        watcher.start()
        self._library_watcher = watcher
        return watcher

    def stop_library_watcher(self) -> None:
        """P5.16：停止监听，可供关闭钩子重复调用。"""
        watcher = getattr(self, "_library_watcher", None)
        if watcher is not None:
            watcher.stop()
            self._library_watcher = None

    def scan_directory(self, directory: str) -> Tuple[int, List[str]]:
        """
        扫描目录并添加书籍（并发 + 限速）
        
        Args:
            directory: 目录路径
            
        Returns:
            Tuple[int, List[str]]: (添加的书籍数量, 失败的文件列表)
        """
        if not os.path.isdir(directory):
            logger.error(f"目录不存在: {directory}")
            return 0, []
        
        # 扫描前读取一次回收站路径索引，避免把已移入回收站、但文件仍在原位的书重新入库。
        try:
            recycle_index = get_recycle_bin(self.db_manager).get_path_index()
        except Exception as exc:  # 回收站表尚未初始化时不应阻断正常扫描
            logger.warning(f"读取回收站路径索引失败，跳过回收站过滤: {exc}")
            recycle_index = None

        # 收集待处理文件（仅支持的格式）
        to_process: List[str] = []
        for root, _, files in os.walk(directory):
            for file in files:
                file_path = os.path.join(root, file)
                file_ext = os.path.splitext(file)[1].lower()
                if file_ext not in SUPPORTED_FORMATS:
                    continue
                if recycle_index and recycle_index.should_skip_scan(file_path):
                    logger.debug(f"扫描跳过回收站文件: {file_path}")
                    continue
                to_process.append(file_path)
        if not to_process:
            logger.info(f"目录 {directory} 无可导入文件")
            return 0, []
        
        # 默认并发与速率
        try:
            max_workers = min(8, max(2, (os.cpu_count() or 4)))
        except Exception:
            max_workers = 4
        rate_per_sec = 10  # 每秒最多处理文件数，可按需调节
        
        # 令牌桶限速
        import time
        import threading
        tokens = {"count": float(rate_per_sec), "last": time.monotonic()}
        lock = threading.Lock()
        def acquire_token():
            while True:
                with lock:
                    now = time.monotonic()
                    elapsed = now - tokens["last"]
                    if elapsed > 0:
                        tokens["count"] = min(float(rate_per_sec), tokens["count"] + elapsed * rate_per_sec)
                        tokens["last"] = now
                    if tokens["count"] >= 1.0:
                        tokens["count"] -= 1.0
                        return
                time.sleep(0.02)
        
        added_count = 0
        failed_files: List[str] = []
        import concurrent.futures
        
        def worker(fp: str) -> bool:
            try:
                acquire_token()
                return bool(self.add_book(fp))
            except Exception as e:
                logger.error(f"添加书籍时出错: {e}")
                return False
        
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(worker, fp): fp for fp in to_process}
            for fut in concurrent.futures.as_completed(futures):
                fp = futures[fut]
                try:
                    ok = fut.result()
                    if ok:
                        added_count += 1
                    else:
                        failed_files.append(fp)
                except Exception:
                    failed_files.append(fp)
        
        logger.info(f"已从目录 {directory} 添加 {added_count} 本书籍")
        return added_count, failed_files
    
    def batch_set_author(self, book_paths: List[str], author: str) -> int:
        """
        批量设置作者
        
        Args:
            book_paths: 书籍路径列表
            author: 作者名称
            
        Returns:
            int: 成功设置的书籍数量
        """
        success_count = 0
        
        for path in book_paths:
            # 尝试多种路径格式进行匹配
            abs_path = os.path.abspath(path)
            normalized_path = os.path.normpath(abs_path)
            
            # 尝试不同的路径格式进行匹配
            matched_path = None
            for book_path in self.books.keys():
                # 直接路径比较
                if book_path == abs_path or book_path == normalized_path:
                    matched_path = book_path
                    break
                # 如果文件存在，使用 samefile 进行更精确的比较
                if os.path.exists(abs_path) and os.path.exists(book_path):
                    try:
                        if os.path.samefile(book_path, abs_path):
                            matched_path = book_path
                            break
                    except OSError:
                        # 如果 samefile 失败，继续尝试其他路径
                        pass
            
            if matched_path and matched_path in self.books:
                book = self.books[matched_path]
                book.author = author
                # 直接更新数据库
                if self.db_manager.update_book(book):
                    success_count += 1
        
        return success_count

    def extract_author_from_path(self, path: str) -> Optional[str]:
        """
        从书籍文件中尝试提取作者（非 .txt/.md 适用；pdf 支持加密后解密再获取）。
        成功返回作者字符串，失败返回 None（静默）。
        """
        try:
            ext = os.path.splitext(path)[1].lower()
            if ext in ('.txt', '.md'):
                return None
            return self._try_extract_author(os.path.abspath(path), ext)
        except Exception:
            return None

    def maybe_update_author(self, book: Book) -> bool:
        """
        若书籍作者为空或为“未知作者”，从文件尝试提取作者并更新数据库。
        成功更新返回 True；未更新或失败返回 False（静默）。
        """
        try:
            current = (book.author or "").strip()
            if current and current != "未知作者":
                return False
            if not book.path or not os.path.exists(book.path):
                return False
            author = self.extract_author_from_path(book.path)
            if author and author != "未知作者":
                book.author = author
                try:
                    return bool(self.db_manager.update_book(book))
                except Exception:
                    return False
            return False
        except Exception:
            return False

    def _safe_async_parse(self, coro_func, *args, **kwargs) -> Optional[Dict[str, Any]]:
        """
        安全调用解析器的异步 parse：
        - 若当前无事件循环：新建 event loop 并运行
        - 若当前有事件循环：在线程池中新建 loop 执行，避免跨 loop 错误
        """
        try:
            import asyncio
            try:
                asyncio.get_running_loop()
                # 已在事件循环内：用线程运行新的事件循环
                import concurrent.futures
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
                    def _run():
                        loop = asyncio.new_event_loop()
                        try:
                            asyncio.set_event_loop(loop)
                            return loop.run_until_complete(coro_func(*args, **kwargs))
                        finally:
                            loop.close()
                    return executor.submit(_run).result(timeout=120)
            except RuntimeError:
                # 无事件循环：直接运行
                loop = asyncio.new_event_loop()
                try:
                    import asyncio as _aio
                    _aio.set_event_loop(loop)
                    return loop.run_until_complete(coro_func(*args, **kwargs))
                finally:
                    loop.close()
        except Exception as e:
            logger.debug(f"安全异步解析失败: {e}")
            return None

    def _try_extract_author(self, abs_path: str, ext: str) -> Optional[str]:
        """
        尝试通过对应解析器解析文件元数据以获取作者：
        - pdf：优先用 PyPDF2 检测是否加密；加密则用 PdfEncryptParser 触发解密流程
        - epub/mobi/azw/azw3：用相应解析器
        - 任何异常/失败均返回 None
        """
        try:
            parser = None
            # PDF 分支：先检测加密
            if ext == '.pdf':
                try:
                    import PyPDF2
                    with open(abs_path, 'rb') as f:
                        reader = PyPDF2.PdfReader(f)
                        is_encrypted = bool(getattr(reader, "is_encrypted", False))
                except Exception:
                    is_encrypted = False
                if is_encrypted:
                    # 加密PDF不在后台解析作者，避免触发密码弹窗
                    result = None
                else:
                    try:
                        from src.parsers.pdf_parser import PdfParser
                        parser = PdfParser()
                        result = self._safe_async_parse(parser.parse, abs_path)
                    except Exception:
                        result = None
            elif ext == '.epub':
                try:
                    from src.parsers.epub_parser import EpubParser
                    parser = EpubParser()
                    result = self._safe_async_parse(parser.parse, abs_path)
                except Exception:
                    result = None
            elif ext == '.mobi':
                try:
                    from src.parsers.mobi_parser import MobiParser
                    parser = MobiParser()
                    result = self._safe_async_parse(parser.parse, abs_path)
                except Exception:
                    result = None
            elif ext in ('.azw', '.azw3'):
                try:
                    from src.parsers.azw_parser import AzwParser
                    parser = AzwParser()
                    result = self._safe_async_parse(parser.parse, abs_path)
                except Exception:
                    result = None
            else:
                result = None

            if isinstance(result, dict):
                # 先看顶层 author
                auth = result.get("author")
                if isinstance(auth, str) and auth.strip() and auth.strip() != "未知作者":
                    return auth.strip()
                # 再看 metadata.author
                meta = result.get("metadata")
                if isinstance(meta, dict):
                    auth2 = meta.get("author")
                    if isinstance(auth2, str) and auth2.strip() and auth2.strip() != "未知作者":
                        return auth2.strip()
            return None
        except Exception:
            return None
    
    def _resolve_book_path(self, path: str) -> Optional[str]:
        """P4.20：按多种路径格式解析 self.books 的键，标签类批量操作共用。"""
        abs_path = os.path.abspath(path)
        normalized_path = os.path.normpath(abs_path)
        for book_path in self.books.keys():
            if book_path == abs_path or book_path == normalized_path:
                return book_path
            if os.path.exists(abs_path) and os.path.exists(book_path):
                try:
                    if os.path.samefile(book_path, abs_path):
                        return book_path
                except OSError:
                    pass
        return None

    def _tag_store(self):
        """P5.8 懒加载 TagManager，避免 Bookshelf 与 TagManager 模块级循环依赖。"""
        store = getattr(self, "_tag_manager", None)
        if store is None:
            from src.core.tag_manager import TagManager
            store = TagManager(self.db_manager)
            self._tag_manager = store
        return store

    def batch_edit_tags(self, book_paths: List[str], tags: List[str], mode: str) -> int:
        """P4.20：覆盖/追加/移除共用的批量标签写入入口；空标签不写入。

        Args:
            book_paths: 书籍路径列表
            tags: 标签列表
            mode: ``TAG_EDIT_OVERWRITE`` / ``TAG_EDIT_APPEND`` / ``TAG_EDIT_REMOVE``

        Returns:
            int: 成功写入的书籍数量
        """
        if mode not in TAG_EDIT_MODES:
            raise ValueError(f"unknown tag edit mode: {mode}")
        names = normalize_tag_list(tags)
        if not names:
            return 0
        success_count = 0
        for path in book_paths:
            matched_path = self._resolve_book_path(path)
            if not matched_path or matched_path not in self.books:
                continue
            book = self.books[matched_path]
            book.tags = apply_tag_edit(book.tags or "", names, mode)
            if self.db_manager.update_book(book):
                try:
                    self._tag_store().sync_book_tags(matched_path, book.tags or "")
                except Exception as exc:
                    logger.warning(f"同步 book_tags 失败（books.tags 展示缓存已写入）: {exc}")
                success_count += 1
        return success_count

    def apply_metadata_rows(self, rows: Sequence[Mapping[str, Any]],
                            fields: Optional[Sequence[str]] = None) -> int:
        """P4.21：CSV 导入与正则改名共用的按 ``path`` 匹配写入入口。

        只写白名单字段，``path`` 仅作匹配键不写回；空值跳过（沿用 P4.20
        「空标签不写入」口径），标签/分类复用 ``normalize_tag_list`` 的拆分规则。

        Returns:
            int: 实际发生变更并成功落库的书籍数量
        """
        allowed = set(fields if fields is not None else METADATA_EDITABLE_FIELDS)
        allowed &= set(METADATA_EDITABLE_FIELDS)
        if not allowed:
            return 0
        updated = 0
        for row in rows:
            raw_path = str(row.get(METADATA_MATCH_FIELD, "")).strip()
            if not raw_path:
                continue
            matched_path = self._resolve_book_path(raw_path)
            if not matched_path or matched_path not in self.books:
                continue
            book = self.books[matched_path]
            changed = False
            for field in METADATA_EDITABLE_FIELDS:
                if field not in allowed or field not in row:
                    continue
                value = metadata_field_text(field, row.get(field, "")).strip()
                if not value:
                    continue
                if field in ("tags", "categories"):
                    new_value: Any = normalize_tag_list([value])
                    if field == "tags":
                        new_value = ",".join(new_value)
                else:
                    new_value = value
                if getattr(book, field, None) != new_value:
                    setattr(book, field, new_value)
                    changed = True
            if changed and self.db_manager.update_book(book):
                updated += 1
        return updated

    def batch_set_tags(self, book_paths: List[str], tags: List[str]) -> int:
        """批量覆盖标签（委托 batch_edit_tags；P4.20 起空列表不再清空）。"""
        return self.batch_edit_tags(book_paths, tags, TAG_EDIT_OVERWRITE)

    def batch_add_tags(self, book_paths: List[str], tags: List[str]) -> int:
        """P4.20：批量追加标签，已存在（繁简/大小写归一后）的标签不重复写入。"""
        return self.batch_edit_tags(book_paths, tags, TAG_EDIT_APPEND)

    def batch_remove_tags(self, book_paths: List[str], tags: List[str]) -> int:
        """P4.20：批量移除指定标签，未命中的标签保持原样。"""
        return self.batch_edit_tags(book_paths, tags, TAG_EDIT_REMOVE)

    def batch_set_categories(self, book_paths: List[str], categories: List[str]) -> int:
        """批量设置书籍分类，返回成功数量。"""
        success_count = 0
        names = [str(c).strip() for c in (categories or []) if str(c).strip()]
        for path in book_paths:
            abs_path = os.path.abspath(path)
            book = self.books.get(abs_path) or self.books.get(os.path.normpath(abs_path))
            if book is None:
                book = self.db_manager.get_book(abs_path)
            if book is None:
                continue
            book.categories = list(names)
            if self.db_manager.update_book_categories(book.path, names):
                if book.path in self.books:
                    self.books[book.path].categories = list(names)
                success_count += 1
        return success_count

    def batch_set_reading_status(self, book_paths: List[str], status: str) -> int:
        """P5.13/P5.14：批量设置阅读状态，返回成功数量。

        与 ``batch_set_categories`` 同构：DB 写入统一走 ``update_book_series_status``
        局部更新入口，成功后同步内存对象，避免只有库里变了、表格仍显示旧状态。
        """
        normalized = normalize_reading_status(status)
        success_count = 0
        for path in book_paths:
            abs_path = os.path.abspath(path)
            if not self.db_manager.update_book_series_status(
                abs_path, reading_status=normalized
            ):
                continue
            book = self.books.get(abs_path) or self.books.get(os.path.normpath(abs_path))
            if book is not None:
                book.reading_status = normalized
            success_count += 1
        return success_count

    
    def batch_delete_books(self, book_paths: List[str], *,
                           operation: str = OP_DELETE,
                           batch_id: Optional[str] = None) -> int:
        """
        批量删除书籍（整批共用同一个回收站批次，可一次性撤销）。

        Args:
            book_paths: 书籍路径列表
            operation: 操作类型
            batch_id: 外部指定的批次 id（例如与合并共用一个批次）

        Returns:
            int: 成功删除的书籍数量
        """
        success_count = 0
        real_batch = batch_id or get_recycle_bin(self.db_manager).create_batch(
            operation, "批量删除"
        )

        for path in book_paths:
            if self.remove_book(path, delete_file=True, operation=operation,
                                reason="批量删除", batch_id=real_batch):
                success_count += 1

        return success_count
    
    def batch_clear_history(self, book_paths: List[str]) -> int:
        """
        批量清除阅读历史记录
        
        Args:
            book_paths: 书籍路径列表
            
        Returns:
            int: 成功清除历史记录的书籍数量
        """
        success_count = 0

        for path in book_paths:
            abs_path = os.path.abspath(path)
            if self.clear_reading_history(abs_path) > 0:
                success_count += 1

        return success_count
    
    @debug_logged
    def export_data(self, export_path: str) -> bool:
        """
        导出书架数据
        
        Args:
            export_path: 导出文件路径
            
        Returns:
            bool: 导出是否成功
        """
        try:
            # 从数据库获取所有书籍
            books = self.db_manager.get_all_books()
            # 从数据库获取阅读历史
            reading_history = self.db_manager.get_reading_history()
            
            export_data = {
                "books": [book.to_dict() for book in books],
                "reading_history": reading_history,
                "export_time": datetime.now().isoformat()
            }
            
            with open(export_path, 'w', encoding='utf-8') as f:
                json.dump(export_data, f, indent=4, ensure_ascii=False)
            
            logger.info(f"书架数据已导出到: {export_path}")
            return True
        except Exception as e:
            logger.error(f"导出书架数据时出错: {e}")
            return False
    
    @debug_logged
    def import_data(self, import_path: str) -> Tuple[int, int]:
        """
        导入书架数据
        
        Args:
            import_path: 导入文件路径
            
        Returns:
            Tuple[int, int]: (导入的书籍数量, 导入的历史记录数量)
        """
        try:
            with open(import_path, 'r', encoding='utf-8') as f:
                import_data = json.load(f)
            
            # 导入书籍
            books_added = 0
            for book_data in import_data.get("books", []):
                try:
                    # 检查文件是否存在
                    if not os.path.exists(book_data["path"]):
                        logger.warning(f"书籍文件不存在，跳过: {book_data['path']}")
                        continue
                        
                    book = Book.from_dict(book_data)
                    # 添加到数据库，并记录用户归属关系
                    if self.db_manager.add_book(book, self.current_user_id):
                        # 更新内存字典（用于向后兼容）
                        self.books[book.path] = book
                        books_added += 1
                except Exception as e:
                    logger.error(f"导入书籍时出错: {e}")
            
            # 导入阅读历史记录
            history_added = 0
            for record in import_data.get("reading_history", []):
                if record not in self.reading_history:
                    self.reading_history.append(record)
                    # 添加到数据库
                    if self.db_manager.add_reading_record(
                        record["book_path"], 
                        record.get("duration", 0),
                        record.get("pages_read", 0)
                    ):
                        history_added += 1
            
            logger.info(f"已导入 {books_added} 本书籍和 {history_added} 条阅读历史记录")
            return books_added, history_added
        except Exception as e:
            logger.error(f"导入书架数据时出错: {e}")
            return 0, 0

    def batch_clear_tags(self, book_paths: List[str]) -> int:
        """批量清空标签（P4.20：复用 _resolve_book_path 消除重复路径匹配）。"""
        if not book_paths:
            return 0
        success_count = 0
        for book_path in book_paths:
            matched_path = self._resolve_book_path(book_path)
            if matched_path and matched_path in self.books:
                book = self.books[matched_path]
                book.tags = ""
                if self.db_manager.update_book(book):
                    success_count += 1
        return success_count

    def batch_convert_traditional_to_simplified(self, book_paths: List[str]) -> int:
        """
        批量繁体转简体
        
        Args:
            book_paths: 书籍路径列表
            
        Returns:
            int: 成功转换的书籍数量
        """
        success_count = 0
        
        # 导入繁体转简体工具
        from src.utils.traditional_simplified import convert_traditional_to_simplified
        from src.utils.file_utils import FileUtils
        
        for path in book_paths:
            # 尝试多种路径格式进行匹配
            abs_path = os.path.abspath(path)
            normalized_path = os.path.normpath(abs_path)
            
            # 尝试不同的路径格式进行匹配
            matched_path = None
            for book_path in self.books.keys():
                # 直接路径比较
                if book_path == abs_path or book_path == normalized_path:
                    matched_path = book_path
                    break
                # 如果文件存在，使用 samefile 进行更精确的比较
                if os.path.exists(abs_path) and os.path.exists(book_path):
                    try:
                        if os.path.samefile(book_path, abs_path):
                            matched_path = book_path
                            break
                    except OSError:
                        # 如果 samefile 失败，继续尝试其他路径
                        pass
            
            if matched_path and matched_path in self.books:
                book = self.books[matched_path]
                
                try:
                    # 获取书籍内容
                    content = book.get_content()
                    if not content:
                        logger.warning(f"无法获取书籍内容: {book.title}")
                        continue
                    
                    # 繁体转简体
                    simplified_content = convert_traditional_to_simplified(content)
                    
                    # 如果内容没有变化，跳过
                    if simplified_content == content:
                        logger.info(f"书籍内容无需转换: {book.title}")
                        continue
                    
                    # 保存转换后的内容到文件
                    if FileUtils.save_content(book.path, simplified_content):
                        # 更新书籍的修改时间
                        book.modified_time = datetime.now()
                        
                        # 更新数据库
                        if self.db_manager.update_book(book):
                            success_count += 1
                            logger.info(f"成功转换书籍: {book.title}")
                        else:
                            logger.error(f"更新数据库失败: {book.title}")
                    else:
                        logger.error(f"保存文件失败: {book.title}")
                        
                except Exception as e:
                    logger.error(f"繁体转简体失败: {book.title}, 错误: {e}")
        
        return success_count

    def batch_typeset_books(self, book_paths: List[str]) -> int:
        """
        批量按当前排版规则重排已落盘的 .txt 书籍。

        用于旧文件复用新的排版修复（标点回粘、智能分段、空格/空行清理等）。
        只处理 .txt；内容与重排结果一致时跳过，避免无谓写盘。

        Args:
            book_paths: 书籍路径列表

        Returns:
            int: 成功重排的书籍数量
        """
        from src.utils.book_typeset import build_body

        success_count = 0
        for path in book_paths:
            abs_path = os.path.abspath(path)
            normalized_path = os.path.normpath(abs_path)

            matched_path = None
            for book_path in self.books.keys():
                if book_path == abs_path or book_path == normalized_path:
                    matched_path = book_path
                    break
                if os.path.exists(abs_path) and os.path.exists(book_path):
                    try:
                        if os.path.samefile(book_path, abs_path):
                            matched_path = book_path
                            break
                    except OSError:
                        pass

            if not matched_path or matched_path not in self.books:
                continue

            book = self.books[matched_path]
            if not str(book.path).lower().endswith('.txt'):
                logger.info(f"跳过非 txt 书籍: {book.title}")
                continue

            try:
                content = book.get_content()
                if not content:
                    logger.warning(f"无法获取书籍内容: {book.title}")
                    continue

                typeset_content = build_body(book.title, {'content': content})
                if typeset_content == content:
                    logger.info(f"书籍内容无需重排: {book.title}")
                    continue

                with open(book.path, 'w', encoding='utf-8') as f:
                    f.write(typeset_content)
                book.modified_time = datetime.now()
                if self.db_manager.update_book(book):
                    success_count += 1
                    logger.info(f"成功重排书籍: {book.title}")
                else:
                    logger.error(f"更新数据库失败: {book.title}")
            except Exception as e:
                logger.error(f"重排书籍失败: {book.title}, 错误: {e}")

        return success_count

    def verify_and_remove_missing_books(self) -> Tuple[int, List[str]]:
        """P4.12：清理缺失整批纳入 OperationLog，operation_id 与回收站批次同源。"""
        log = self._get_operation_log()
        op_id = log.begin(OP_MISSING, note="清理文件已缺失的书籍")
        self._last_operation_id = op_id
        try:
            count, paths = self._remove_missing_with_batch(op_id)
        except Exception as exc:
            log.fail(op_id, fail_count=1, error=str(exc))
            raise
        log.success(op_id, success_count=count)
        return count, paths

    def _get_operation_log(self):
        """P4.12：批次日志 DI 入口；未注入时回退应用单例。"""
        injected = getattr(self, "operation_log", None)
        if injected is not None:
            return injected
        from src.core.operation_log import OperationLog
        return OperationLog.get_instance()

    def _remove_missing_with_batch(self, op_id: str) -> Tuple[int, List[str]]:
        """
        验证并删除不存在的书籍
        
        Returns:
            Tuple[int, List[str]]: (删除的书籍数量, 删除的书籍路径列表)
        """
        removed_count = 0
        removed_books = []
        # P4.12：批次由外层 log.begin 创建，op_id 即 recycle_batches.batch_id

        # 获取所有书籍
        all_books = self.get_all_books()
        
        for book in all_books:
            if not os.path.exists(book.path):
                # 书籍文件不存在，删除该书籍（记录进回收站，可恢复元数据）
                if self.remove_book(book.path, operation=OP_MISSING,
                                    reason="文件已不存在", batch_id=op_id):
                    removed_count += 1
                    removed_books.append(book.path)
                    logger.info(f"删除不存在书籍: {book.title} ({book.path})")
        
        logger.info(f"验证完成: 删除了 {removed_count} 本不存在的书籍")
        return removed_count, removed_books

    def _get_merge_site_storage_dir(self, site_id: int, title: str) -> Optional[str]:
        """按指定书籍网站计算合并产物的落盘目录，与爬虫的站点目录布局保持一致。

        站点未配置 storage_folder 时回退到书籍库根目录。站点不存在或配置异常时
        返回 None，调用方将沿用源书所在目录。
        """
        try:
            from src.utils.storage_layout import get_crawl_storage_dir

            site = self.db_manager.get_novel_site_by_id(int(site_id))
            if not site:
                logger.warning(f"合并指定的书籍网站不存在: {site_id}")
                return None
            site_name = (site.get("name") or "").strip()
            if not site_name:
                return None

            storage_folder = (site.get("storage_folder") or "").strip()
            if not storage_folder:
                try:
                    from src.config.config_manager import ConfigManager
                    storage_folder = (
                        ConfigManager.get_instance().get_config()
                        .get("paths", {}).get("library", "") or ""
                    )
                except Exception as e:
                    logger.debug(f"读取书籍库配置失败，回退到书架数据目录: {e}")
                    storage_folder = ""
            base_dir = os.path.expanduser(storage_folder) if storage_folder.strip() else self.data_dir
            return get_crawl_storage_dir(base_dir, site_name, title)
        except Exception as e:
            logger.error(f"计算网站存储目录失败 [site_id={site_id}]: {e}")
            return None

    def merge_books(self, book_paths: List[str], new_title: str, new_author: str = "",
                    new_tags: str = "", *, batch_id: Optional[str] = None,
                    operation: str = OP_MERGE,
                    site_id: Optional[int] = None) -> Optional[Book]:
        """
        合并多本书籍为一个新文件。

        源书籍不会真正删除，而是连同新生成的合并文件一起登记到同一个回收站
        批次；误操作后可在回收站「撤销本次操作」，源书与全部关联数据会恢复，
        本次生成的新书则被移除。

        Args:
            book_paths: 要合并的书籍路径列表（按顺序）
            new_title: 新书籍的标题
            new_author: 新书籍的作者（可选）
            new_tags: 新书籍的标签（可选）
            batch_id: 外部批次 id（批量合并时整批共用一个 id）
            operation: 操作类型（merge / batch_merge）
            site_id: 指定的书籍网站 ID；提供时合并产物按该网站的存储目录落盘，
                     否则沿用第一本源书所在目录

        Returns:
            Optional[Book]: 合并后的新书籍对象，如果合并失败则返回None
        """
        if not book_paths:
            logger.error("没有选择要合并的书籍")
            return None
        
        if len(book_paths) < 2:
            logger.error("至少需要选择2本书籍进行合并")
            return None

        recycle_bin = get_recycle_bin(self.db_manager)
        real_batch = batch_id or recycle_bin.create_batch(operation, f"合并为 {new_title}")
        
        try:
            # 获取要合并的书籍对象
            books_to_merge = []
            for path in book_paths:
                book = self.get_book(path)
                if book and os.path.exists(book.path):
                    books_to_merge.append(book)
                else:
                    logger.warning(f"书籍不存在或无法读取: {path}")
            
            if len(books_to_merge) < 2:
                logger.error("有效的可合并书籍数量不足")
                return None
            
            # 落盘目录：指定了书籍网站时按该网站目录存放，否则沿用第一本源书的目录
            target_dir = os.path.dirname(books_to_merge[0].path)
            if site_id is not None:
                site_dir = self._get_merge_site_storage_dir(site_id, new_title)
                if site_dir:
                    target_dir = site_dir

            # 生成新的文件名
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            new_filename = f"{new_title}_{timestamp}.txt"
            new_filepath = os.path.join(target_dir, new_filename)
            os.makedirs(target_dir, exist_ok=True)
            
            # 合并书籍内容：每本书先统一重排（无论新旧格式），再用空行分隔拼接
            # 同时记录每本源书重排段在合并全文中的偏移，供阅读进度/书签位置映射
            merged_content = []
            source_segments = []
            merged_offset = 0
            for i, book in enumerate(books_to_merge):
                try:
                    # 读取书籍内容
                    content = self._read_book_content(book)
                    if content and content.strip():
                        # 去掉开头可能的书名行，避免与重排后写入的书名重复
                        clean = strip_leading_title(content, book.title)
                        # 切分章节后统一重排，旧书也一并归一化为固定排版
                        try:
                            chapters = split_chapters(clean)
                            if any(c.get("title") not in ("全文", "未命名章节") for c in chapters):
                                typeset = typeset_body(book.title, chapters=chapters)
                            else:
                                typeset = typeset_body(book.title, single_content=clean)
                        except Exception:
                            # 重排异常时退回原内容，保证合并不中断
                            typeset = content.rstrip() + "\n"
                        source_segments.append({
                            "path": book.path,
                            "title": book.title,
                            "raw_content": content,
                            "typeset": typeset,
                            "offset": merged_offset,
                            "length": len(typeset),
                        })
                        merged_content.append(typeset)
                        merged_offset += len(typeset)
                        merged_content.append("\n\n")  # 书籍之间空行分隔（不再使用分隔符）
                        merged_offset += 2
                    else:
                        logger.warning(f"无法读取书籍内容: {book.title}")
                except Exception as e:
                    logger.error(f"读取书籍内容失败 {book.title}: {e}")

            merged_full_text = ''.join(merged_content)
            # 写入合并后的文件
            # 按合并逻辑：无论书籍内容是否为空都生成新合并文件（全为空时即生成空文件）
            with open(new_filepath, 'w', encoding='utf-8') as f:
                f.write(merged_full_text)
            
            # 确定合并后的书籍作者
            if new_author:
                # 如果用户指定了作者，使用指定的作者
                final_author = new_author
            else:
                # 获取所有被合并书籍的author
                authors = [book.author for book in books_to_merge if book.author]
                if not authors:
                    # 如果没有author，使用默认值
                    final_author = "未知作者"
                else:
                    # 简繁 / 大小写视为同一作者；保留首次出现的原文用于展示
                    unique_authors = {}
                    for author in authors:
                        unique_authors.setdefault(normalize_match_text(author), author)
                    if len(unique_authors) == 1:
                        final_author = authors[0]
                    else:
                        import random
                        final_author = random.choice(list(unique_authors.values()))
            
            if new_tags:
                final_tags = new_tags
            else:
                # 标签去重同样忽略简繁与大小写差异，保留原始写法
                unique_tags = {}
                for book in books_to_merge:
                    for tag in (book.tags or "").split(","):
                        tag = tag.strip()
                        if tag:
                            unique_tags.setdefault(normalize_match_text(tag), tag)
                final_tags = ",".join(unique_tags.values())
            
            # 创建新的书籍对象并添加到书架
            new_book = self.add_book(
                new_filepath, 
                title=new_title,
                author=final_author,
                tags=final_tags
            )
            
            if new_book:
                # 【关键】删除原书籍之前先登记合并溯源。
                # 合并会删掉源文件与源爬取历史记录，原始书籍ID就此丢失，
                # 之后再点「自动爬取」会把这些已经爬过的书重新爬一遍。
                # 这里按文件路径反查出来源站点与书籍ID并记入账本与溯源表。
                try:
                    self.db_manager.register_merged_sources_by_paths(
                        new_filepath, [b.path for b in books_to_merge]
                    )
                except Exception as e:
                    # 溯源失败不阻断合并本身
                    logger.error(f"登记合并溯源失败: {e}")

                # 登记本次生成的新文件：撤销该批次时会移除它，完整回到合并前
                try:
                    recycle_bin.add_created_paths(real_batch, [new_filepath])
                except Exception as e:
                    logger.error(f"登记合并产物失败: {e}")

                # 删除源书之前迁移阅读进度与书签：进度写在新书路径上，
                # 撤销合并时随新书一并移除、源书进度从回收站快照恢复。
                try:
                    from src.core.merged_reading_progress import migrate_merge_reading_progress
                    migrate_merge_reading_progress(
                        self.db_manager,
                        source_segments=source_segments,
                        merged_path=new_book.path,
                        merged_title=new_title,
                        merged_content=merged_full_text,
                        merged_author=getattr(new_book, "author", final_author),
                        merged_format=getattr(new_book, "format", ".txt"),
                    )
                except Exception as e:
                    logger.error(f"迁移合并阅读进度失败（不阻断合并）: {e}")

                # 删除原书籍（记录 + 文件统一进入回收站，可按批次整体恢复）
                deleted_count = 0
                for book in books_to_merge:
                    if self.remove_book(
                        book.path,
                        delete_file=True,
                        operation=operation,
                        reason=f"合并为 {new_title} 的源文件",
                        batch_id=real_batch,
                    ):
                        deleted_count += 1

                logger.info(f"成功合并 {len(books_to_merge)} 本书籍为 {new_title}，删除了 {deleted_count} 本原书籍")
                return new_book
            else:
                # 如果添加新书籍失败，删除合并的文件（失败回滚，无需进回收站）
                try:
                    os.remove(new_filepath)
                except OSError:
                    pass
                logger.error("添加合并后的书籍到书架失败")
                return None
                
        except Exception as e:
            logger.error(f"合并书籍时出错: {e}")
            return None
    
    def _read_book_content(self, book: Book) -> Optional[str]:
        """
        读取书籍内容
        
        Args:
            book: 书籍对象
            
        Returns:
            Optional[str]: 书籍内容，如果读取失败则返回None
        """
        try:
            # 根据文件格式使用不同的解析器
            if book.format == ".txt":
                with open(book.path, 'r', encoding='utf-8') as f:
                    return f.read()
            elif book.format == ".md":
                with open(book.path, 'r', encoding='utf-8') as f:
                    return f.read()
            else:
                # 对于其他格式，尝试使用相应的解析器
                from src.parsers.parser_factory import ParserFactory
                parser = ParserFactory.create_parser(book.path)
                if parser:
                    content = parser.parse(book.path)
                    if hasattr(content, 'get_text'):
                        return content.get_text()
                    elif isinstance(content, str):
                        return content
                    else:
                        logger.warning(f"不支持的解析器返回类型: {type(content)}")
                else:
                    logger.warning(f"找不到合适的解析器: {book.format}")
        except Exception as e:
            logger.error(f"读取书籍内容失败 {book.title}: {e}")
        
        return None

    # 伪用户系统：设置当前用户
    def set_current_user(self, user_id: Optional[int], role: str = "user") -> None:
        self.current_user_id = user_id
        self.current_user_role = role or "user"
        # 切换用户后，刷新书籍加载
        try:
            self._load_books()
        except Exception:
            pass

    def rename_book(self, book_path: str, new_title: str,
                    display_title: Optional[str] = None) -> bool:
        """
        重命名书籍
        
        Args:
            book_path: 原书籍路径
            new_title: 用于生成磁盘文件名的新书名
            display_title: 可选，写入数据库的显示书名；文件名带时间戳等后缀时，
                           用它保证 books.title 与 crawl_history.novel_title 一致
            
        Returns:
            bool: 重命名是否成功
        """
        try:
            # 获取书籍对象
            book = self.get_book(book_path)
            if not book:
                logger.error(f"未找到书籍: {book_path}")
                return False
            
            # 只有文件名与数据库显示名都没变化时才跳过。不能只比较 book.title：
            # 爬取管理改名时 books.title 可能已被同步，但磁盘文件名仍是旧的。
            effective_title = display_title or new_title
            current_file_title = os.path.splitext(os.path.basename(book.path))[0]
            if new_title == current_file_title and effective_title == book.title:
                logger.warning(f"新书名与原书名相同: {new_title}")
                return False
            
            # 获取原文件信息
            old_file_path = book.path
            old_file_dir = os.path.dirname(old_file_path)
            old_file_ext = os.path.splitext(old_file_path)[1]
            
            # 生成新文件名（保持原后缀名）
            new_file_name = f"{new_title}{old_file_ext}"
            new_file_path = os.path.join(old_file_dir, new_file_name)
            
            # 检查新文件是否已存在（同路径即文件本身，不算冲突）
            if (os.path.exists(new_file_path)
                    and os.path.abspath(new_file_path) != os.path.abspath(old_file_path)):
                logger.error(f"目标文件已存在: {new_file_path}")
                return False
            
            # 重命名物理文件
            try:
                os.rename(old_file_path, new_file_path)
                logger.info(f"文件重命名成功: {old_file_path} -> {new_file_path}")
            except Exception as e:
                logger.error(f"文件重命名失败: {e}")
                return False
            
            # 更新书籍对象
            old_path = book.path
            book.path = new_file_path
            book.title = effective_title
            
            # 更新数据库中的书籍记录（使用旧路径定位记录）
            if not self.db_manager.update_book(book, old_path):
                logger.error("更新数据库书籍记录失败")
                # 如果数据库更新失败，回滚文件重命名
                try:
                    os.rename(new_file_path, old_file_path)
                    logger.info("数据库更新失败，已回滚文件重命名")
                except Exception as e:
                    logger.error(f"回滚文件重命名失败: {e}")
                return False
            
            # 更新相关表中的书籍路径引用
            self._update_book_references(old_path, new_file_path)

            # 路径引用更新会按新文件名反推爬取历史书名，统一回写显示名
            if display_title:
                self.db_manager.sync_book_title(new_file_path, display_title)
            
            # 更新内存中的书籍记录
            if old_path in self.books:
                del self.books[old_path]
                self.books[new_file_path] = book
            
            logger.info(f"书籍重命名成功: {old_path} -> {new_file_path}")
            return True
            
        except Exception as e:
            logger.error(f"重命名书籍失败: {e}")
            return False
    
    def _update_book_references(self, old_path: str, new_path: str) -> None:
        """
        更新相关表中的书籍路径引用
        
        Args:
            old_path: 原书籍路径
            new_path: 新书籍路径
        """
        try:
            # 更新书签表
            self.db_manager.update_bookmarks_path(old_path, new_path)
            
            # 更新爬取历史表
            self.db_manager.update_crawl_history_path(old_path, new_path)
            
            # 更新阅读历史表
            self.db_manager.update_reading_history_path(old_path, new_path)
            
            # 更新用户书籍关联表
            self.db_manager.update_user_books_path(old_path, new_path)
            
            # 更新词汇表
            self.db_manager.update_vocabulary_path(old_path, new_path)
            
            logger.info(f"已更新相关表中的书籍路径引用: {old_path} -> {new_path}")
            
        except Exception as e:
            logger.error(f"更新书籍路径引用失败: {e}")
            raise
    
    def load_author_options(self) -> List[tuple]:
        """
        加载作者选项列表（延迟加载，避免重复数据库查询）
        
        Returns:
            List[tuple]: 作者选项列表 [(显示名称, 值), ...]
        """
        # 创建基础选项
        author_options = [("全部来源", "all")]
        
        try:
            # 获取所有书籍
            all_books = self.get_all_books()
            # 提取所有作者，去重并排序
            authors = sorted(set(book.author for book in all_books if book.author and book.author.strip()))
            for author in authors:
                author_options.append((author, author))
            
        except Exception as e:
            logger.warning(f"读取作者列表失败: {e}")
        
        return author_options
    
    def update_book_progress(self, book_path: str, progress: float, scroll_top: int, scroll_height: int) -> bool:
        """
        更新书籍阅读进度
        
        Args:
            book_path: 书籍路径
            progress: 阅读进度 (0.0-1.0)
            scroll_top: 滚动位置
            scroll_height: 总高度
            
        Returns:
            bool: 更新是否成功
        """
        try:
            import json
            from datetime import datetime
            
            # 获取当前书籍元数据
            metadata_json = self.db_manager.get_book_metadata(book_path, self.current_user_id)
            metadata = {}
            
            if metadata_json:
                try:
                    metadata = json.loads(metadata_json)
                except json.JSONDecodeError:
                    logger.warning(f"解析书籍元数据失败: {book_path}")
                    metadata = {}
            
            # 更新进度相关字段
            metadata.update({
                'reading_progress': progress,
                'scroll_top': scroll_top,
                'scroll_height': scroll_height,
                'last_read_date': datetime.now().isoformat()
            })
            
            # 保存更新后的元数据
            success = self.db_manager.save_book_metadata(
                book_path, 
                json.dumps(metadata, ensure_ascii=False), 
                self.current_user_id
            )
            
            if success:
                # 更新缓存
                if book_path in self._reading_info_cache:
                    self._reading_info_cache[book_path]['reading_progress'] = progress
                    self._reading_info_cache[book_path]['last_read_date'] = metadata['last_read_date']
                
                logger.info(f"书籍进度更新成功: {book_path} - {progress * 100:.2f}%")
            
            return success
            
        except Exception as e:
            logger.error(f"更新书籍进度失败: {e}")
            return False
    
    def get_book_progress(self, book_path: str) -> Optional[Dict[str, Any]]:
        """
        获取书籍阅读进度
        
        Args:
            book_path: 书籍路径
            
        Returns:
            Optional[Dict[str, Any]]: 进度数据，包含progress, scroll_top, scroll_height等
        """
        try:
            import json
            
            # 获取书籍元数据
            metadata_json = self.db_manager.get_book_metadata(book_path, self.current_user_id)
            
            if not metadata_json:
                return None
            
            try:
                metadata = json.loads(metadata_json)
                
                # 提取进度相关字段
                progress_data = {
                    'progress': metadata.get('reading_progress', 0.0),
                    'scroll_top': metadata.get('scroll_top', 0),
                    'scroll_height': metadata.get('scroll_height', 0),
                    'last_read_date': metadata.get('last_read_date'),
                    'current_page': metadata.get('current_page', 0),
                    'total_pages': metadata.get('total_pages', 0),
                    'word_count': metadata.get('word_count', 0)
                }
                
                return progress_data
                
            except json.JSONDecodeError:
                logger.warning(f"解析书籍元数据失败: {book_path}")
                return None
                
        except Exception as e:
            logger.error(f"获取书籍进度失败: {e}")
            return None
    
    def get_recent_books(self, limit: int = 1) -> List[Any]:
        """
        获取最近阅读的书籍
        
        Args:
            limit: 返回的书籍数量限制
            
        Returns:
            List[Any]: 最近阅读的书籍列表
        """
        try:
            # 获取所有书籍
            all_books = self.get_all_books()
            
            # 为每本书获取阅读信息
            books_with_info = []
            for book in all_books:
                reading_info = self.get_book_reading_info(book.path)
                if reading_info and reading_info.get('last_read_date'):
                    book.last_read_date = reading_info['last_read_date']
                    book.reading_progress = reading_info.get('reading_progress', 0)
                    books_with_info.append(book)
            
            # 按最后阅读日期排序
            books_with_info.sort(key=lambda x: x.last_read_date, reverse=True)
            
            return books_with_info[:limit]
            
        except Exception as e:
            logger.error(f"获取最近阅读书籍失败: {e}")
            return []