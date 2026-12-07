"""
书架屏幕
"""


import os
import re
import unicodedata
from typing import Dict, Any, Optional, List, ClassVar, Set
from webbrowser import get
from src.core import book
from src.core.book import Book
from dataclasses import dataclass

from textual.app import ComposeResult
from textual.screen import Screen
from textual.containers import Container, Vertical, Horizontal, Grid, VerticalScroll
from textual.widgets import Static, Button, Label, Header, Footer, LoadingIndicator, Input, Select, Switch
from textual.widgets import DataTable
from src.ui.components.paging_data_table import PagingDataTable
from textual.reactive import reactive
from textual import on, events

from src.locales.i18n_manager import get_global_i18n
from src.themes.theme_manager import ThemeManager
from src.core.bookshelf import Bookshelf
from src.core.book_manager import BookManager
from src.core.library_filter import LibraryFilter, matches_book
from src.core.statistics_direct import StatisticsManagerDirect

from src.utils.book_title_utils import normalize_book_title, normalize_search_keyword
from src.core.database_manager import DatabaseManager
from src.ui.dialogs.batch_ops_dialog import BatchOpsDialog
from src.ui.dialogs.category_picker_dialog import CategoryPickerDialog
from src.ui.dialogs.search_dialog import SearchDialog
from src.ui.dialogs.sort_dialog import SortDialog
from src.ui.dialogs.directory_dialog import DirectoryDialog
from src.ui.dialogs.file_chooser_dialog import FileChooserDialog
from src.ui.messages import RefreshBookshelfMessage
from src.ui.styles.style_manager import apply_style_isolation
from src.config.default_config import SUPPORTED_FORMATS
from src.utils.logger import get_logger
from src.utils.string_utils import normalize_match_text

logger = get_logger(__name__)

class BookshelfScreen(Screen[None]):
    """书架屏幕"""
    
    TITLE: ClassVar[Optional[str]] = None  # 在运行时设置
    CSS_PATH="../styles/bookshelf_overrides.tcss"
    # 挂载后把焦点交给书籍表格，确保方向键边界翻页可用
    # （避免被搜索框/筛选 Select 抢走焦点导致翻页失效）
    auto_focus = "#books-table"
    BINDINGS: ClassVar[list[tuple[str, str, str]]] = [
        ("a", "add_book", get_global_i18n().t('common.add')),
        ("D", "scan_directory", get_global_i18n().t('common.scan_dir')),
        # ("s", "search_book", get_global_i18n().t('common.search')),
        # ("r", "sort_books", get_global_i18n().t('common.sort')),
        ("l", "batch_ops", get_global_i18n().t('common.batch_ops')),
        ("G", "get_books", get_global_i18n().t('common.get_books')),
        ("R", "refresh_bookshelf", get_global_i18n().t('common.refresh')),
        ("d", "delete_book", get_global_i18n().t('bookshelf.shortcut_d')),
        ("x", "clear_search_params", get_global_i18n().t('common.clear_search')),
        ("g", "toggle_smart_search", get_global_i18n().t('crawler.smart_search')),
        ("j", "jump_to", get_global_i18n().t('bookshelf.jump_to')),
        ("v", "preview_book", get_global_i18n().t('common.preview_book')),
        ("F", "view_current_file", get_global_i18n().t('common.view_file')),
        ("y", "copy_title", get_global_i18n().t('common.copy_title')),
        ("b", "open_in_browser", get_global_i18n().t('common.browser_read')),
        ("i", "view_book_details", get_global_i18n().t('book_details.shortcut_i')),
        ("f", "open_library_filter", get_global_i18n().t('library_filter.button')),
        ("T", "find_similar", get_global_i18n().t('common.shortcut_T')),
    ]
    # 支持的书籍文件扩展名（从配置文件读取）
    SUPPORTED_EXTENSIONS = set(SUPPORTED_FORMATS)
    
    @on(RefreshBookshelfMessage)
    def handle_refresh_message(self, message: RefreshBookshelfMessage) -> None:
        """处理刷新书架消息"""
        self.logger.info("接收到书架刷新消息，正在重新加载书籍数据...")
        # 强制重新加载书架数据，确保数据同步
        try:
            # 重新加载书架数据（从数据库重新获取）
            self.bookshelf._load_books()
            self.logger.info("书架数据已重新加载")
        except Exception as e:
            self.logger.warning(f"重新加载书架数据失败: {e}")

        # 刷新时保持当前搜索条件
        self._load_books(
            search_keyword=self._search_keyword,
            search_format=self._search_format,
            search_author=self._search_author,
            from_search=self._search_keyword != "" or self._search_format != "all" or self._search_author != "all"
        )
        self.logger.info("书架数据已刷新")
    
    def __init__(self, theme_manager: ThemeManager, bookshelf: Bookshelf, statistics_manager: StatisticsManagerDirect, book_manager: Optional["BookManager"] = None):
        """
        初始化书架屏幕
        
        Args:
            theme_manager: 主题管理器
            bookshelf: 书架
            statistics_manager: 统计管理器
            book_manager: 可选的共享书籍管理器；为 None 时内部新建（建议由 app 共享同一实例）
        """
        super().__init__()
        self.theme_manager = theme_manager
        self.bookshelf = bookshelf
        self.statistics_manager = statistics_manager
        self.book_manager = book_manager if book_manager is not None else BookManager(bookshelf)
        self.title = get_global_i18n().t("common.bookshelf")
        # 设置类的TITLE属性
        self.__class__.TITLE = self.title
        self.logger = get_logger(__name__)
        
        # 初始化序号到书籍路径的映射
        self._book_index_mapping: Dict[str, str] = {}
        # 初始化行键到书籍路径的映射
        self._row_key_mapping: Dict[str, str] = {}
        
        # 分页相关属性
        self._current_page = 1
        self._books_per_page = 15
        self._total_pages = 1
        self._all_books: List[Book] = []
        
        # 分页优化：缓存和性能相关
        self._books_cache: Dict[str, List[Book]] = {}  # 缓存搜索结果
        self._last_cache_key = ""  # 上次缓存键
        self._cache_timestamp = 0  # 缓存时间戳
        self._cache_ttl = 300  # 缓存有效期（秒）
        self._cache_max_size = 1000  # 最大缓存条目数
        self._cache_hits = 0  # 缓存命中次数
        self._cache_misses = 0  # 缓存未命中次数
        self._cache_eviction_policy = "lru"  # 缓存淘汰策略
        self._cache_memory_limit = 100 * 1024 * 1024  # 内存限制100MB
        
        # 表格初始化状态
        self._table_initialized = False
        
        # 初始化数据表列
        self.columns = [
            ("ID", "id"),
            (get_global_i18n().t("common.book_name"), "title"),
            (get_global_i18n().t("common.author"), "author"),
            (get_global_i18n().t("common.format"), "format"),
            (get_global_i18n().t("common.size"), "size"),  # 新增文件大小列
            (get_global_i18n().t("bookshelf.last_read"), "last_read"),
            (get_global_i18n().t("common.progress"), "progress"),
            (get_global_i18n().t("common.tag"), "tags"),
            (get_global_i18n().t("common.categories"), "categories"),
            (get_global_i18n().t("common.set_categories"), "categories_action"),
            (get_global_i18n().t("common.read"), "read_action"),  # 阅读按钮列
            (get_global_i18n().t("common.browser"), "browser_read_action"),  # 浏览器阅读按钮列
            (get_global_i18n().t("common.view_file"), "view_action"),  # 查看文件按钮列
            (get_global_i18n().t("common.rename"), "rename_action"),  # 重命名按钮列
            (get_global_i18n().t("common.preview"), "preview_action"),  # 预览按钮列
            (get_global_i18n().t("common.delete"), "delete_action"),  # 删除按钮列
            (get_global_i18n().t("book_details.view_details"), "details_action"),  # 查看详情按钮列
        ]
        
        # 初始化搜索状态变量
        self._search_keyword = ""
        self._normalized_search_keyword = ""  # 规范化后的搜索关键词（用于实际搜索）
        self._similar_search_core = ""  # T键同类搜索的核心书名键；非空时走精确匹配
        self._search_format = "all"
        self._search_author = "all"
        # 数据完整性 / 阅读状态等高级筛选条件（无作者、无标签、无文件…）
        self._library_filter: Optional[LibraryFilter] = None
        # 相似书名分组：当前阈值与结果缓存（键 = 书库签名 + 阈值）
        self._similar_threshold: float = 0.6
        self._similar_groups_cache: Dict[tuple, List[Any]] = {}

        # 搜索历史（存储最近10个搜索关键词）
        self._search_history: List[str] = []
        self._max_search_history = 10
        
        # 初始化加载指示器变量
        self.loading_indicator = None
        
        # 作者列表缓存（性能优化）
        self._author_options_cache = None
        self._author_options_loaded = False
        
        # 阅读信息缓存（性能优化）
        self._reading_info_cache: Dict[str, Dict[str, Any]] = {}
        self._reading_info_cache_timestamp: Dict[str, float] = {}
        self._reading_info_cache_ttl = 60  # 缓存60秒

        # 排序相关属性
        self._sort_column: Optional[str] = None  # 当前排序的列
        self._sort_reverse: bool = True  # 排序方向，True表示倒序
    

    
    def compose(self) -> ComposeResult:
        """
        组合书架屏幕界面
        
        Returns:
            ComposeResult: 组合结果
        """
        # 动态生成搜索选择框选项
        search_options = [(get_global_i18n().t("common.all_formats"), "all")]
        # 根据SUPPORTED_EXTENSIONS生成格式选项
        for ext in self.SUPPORTED_EXTENSIONS:
            # 去掉点号，转换为大写作为显示名称
            display_name = ext.upper().lstrip('.')
            search_options.append((display_name, ext.lstrip('.')))

        # 使用 Bookshelf 类的 load_author_options 方法加载作者选项
        author_options = self.bookshelf.load_author_options()
        sort_key_options = [
            (get_global_i18n().t("common.book_name"), 'book_name'),
            (get_global_i18n().t("common.author"), 'author'),
            (get_global_i18n().t("bookshelf.add_date"), 'add_date'),
            (get_global_i18n().t("bookshelf.last_read"), 'last_read'),
            (get_global_i18n().t("common.progress"), 'progress'),
            (get_global_i18n().t("bookshelf.file_size"), 'file_size'),
        ]
        sort_order_options = [
            (get_global_i18n().t("sort.ascending"), "asc"),
            (get_global_i18n().t("sort.descending"), "desc"),
        ]

        yield Header()
        yield Container(
            Grid(
                # 顶部标题和工具栏
                Vertical(
                    Label(get_global_i18n().t("bookshelf.library"), id="bookshelf-sub-title"),
                    Horizontal(
                        Button(get_global_i18n().t("common.add_book"), id="add-book-btn", classes="btn"),
                        Button(get_global_i18n().t("common.scan_dir"), id="scan-directory-btn", classes="btn"),
                        # Button(get_global_i18n().t("common.search"), id="search-btn", classes="btn"),
                        # Button(get_global_i18n().t("common.sort"), id="sort-btn", classes="btn"),
                        Button(get_global_i18n().t("common.batch_ops"), id="batch-ops-btn", classes="btn"),
                        Button(get_global_i18n().t("recycle_bin.open"), id="recycle-bin-btn", classes="btn"),
                        Button(get_global_i18n().t("common.get_books"), id="get-books-btn", classes="btn"),
                        Button(get_global_i18n().t("common.refresh"), id="refresh-btn", classes="btn"),
                        Button(get_global_i18n().t("common.back"), id="back-btn", classes="btn"),
                        id="bookshelf-toolbar",
                        classes="btn-row"
                    ),
                    Horizontal(
                        # 排序
                        Select(
                            id="sort-key-radio",
                            options=sort_key_options, 
                            prompt=get_global_i18n().t("sort.sort_by"),
                            classes="bookshelf-sort-key"
                        ),
                        Select(
                            id="sort-order-radio",
                            options=sort_order_options,
                            prompt=get_global_i18n().t("sort.order"),
                            classes="bookshelf-sort-order"
                        ),
                        # 搜索
                        Input(
                            placeholder=get_global_i18n().t("search.placeholder"),
                            id="bookshelf-search-input",
                            classes="bookshelf-search-input"
                        ),
                        # 搜索按钮：点击或回车后才触发搜索
                        Button(get_global_i18n().t("common.search"), id="bookshelf-search-btn", classes="btn bookshelf-search-btn"),
                        Label(get_global_i18n().t("crawler.smart_search"), id="bookshelf-smart-search-label"),
                        Switch(value=True, id="bookshelf-smart-search-switch"),
                        Select(
                            id="bookshelf-format-filter",
                            options=search_options, 
                            value="all",
                            prompt=get_global_i18n().t("common.select_ext_prompt"),
                            classes="bookshelf-search-select"
                        ),
                        Select(
                            id="bookshelf-source-filter",
                            options=author_options,
                            value="all",
                            prompt=get_global_i18n().t("bookshelf.select_source"),
                            classes="bookshelf-source-select"
                        ),
                        Button(get_global_i18n().t("library_filter.button"), id="filter-btn", classes="btn bookshelf-search-btn"),
                        Button(get_global_i18n().t("similar_books.button"), id="similar-books-btn", classes="btn bookshelf-search-btn"),
                        id="bookshelf-search-bar",
                        classes="bookshelf-search-bar"
                    ),
                    id="bookshelf-header",
                    classes="bookshelf-header-vertical"
                ),
                # 中间数据表区域
                Vertical(
                    PagingDataTable(id="books-table"),
                ),
                # 书籍统计信息区域
                Vertical(
                    Label("", id="books-stats-label"),
                    id="books-stats-area"
                ),
                # 底部状态栏（分页导航和统计信息）
                Horizontal(
                    Button("◀◀", id="first-page-btn", classes="pagination-btn"),
                    Button("◀", id="prev-page-btn", classes="pagination-btn"),
                    Label("", id="page-info", classes="page-info"),
                    Button("▶", id="next-page-btn", classes="pagination-btn"),
                    Button("▶▶", id="last-page-btn", classes="pagination-btn"),
                    Button(get_global_i18n().t("bookshelf.jump_to"), id="jump-page-btn", classes="pagination-btn"),
                    id="pagination-bar",
                    classes="pagination-bar"
                ),
                # id="bookshelf-container"
            ),
            id="bookshelf-screen",
            classes="bookshelf-screen"
        )
        yield Footer()
    
    def on_mount(self) -> None:
        """屏幕挂载时的回调"""
        # 应用样式隔离
        apply_style_isolation(self)
        
        # 应用主题
        self.theme_manager.apply_theme_to_screen(self)
        
        # Grid 的行高分配交由 bookshelf_overrides.tcss 控制（35% 40% 10% 15%），
        # 这里不再用代码覆盖，避免与 CSS 不一致导致顶部搜索栏被裁切
        
        # 原生 LoadingIndicator（初始隐藏），挂载到书籍统计区域
        try:
            self.loading_indicator = LoadingIndicator(id="bookshelf-loading-indicator")
            self.loading_indicator.display = False
            loading_area = self.query_one("#books-stats-area")
            loading_area.mount(self.loading_indicator)
        except Exception:
            pass
        
        # 初始化数据表（每次挂载时确保列已正确添加）
        table = self.query_one("#books-table", DataTable)
        
        # 清除现有列，重新添加（确保虚拟滚动组件列正确）
        table.clear(columns=True)
        
        # 根据权限过滤操作列
        can_read = getattr(self.app, "has_permission", lambda k: True)("bookshelf.read")
        can_view = getattr(self.app, "has_permission", lambda k: True)("bookshelf.view_file")
        can_delete = getattr(self.app, "has_permission", lambda k: True)("bookshelf.delete_book")
        cols = []
        for label, key in self.columns:
            if key == "read_action" and not can_read:
                continue
            if key == "browser_read_action" and not can_read:
                continue
            if key == "view_action" and not can_view:
                continue
            if key == "delete_action" and not can_delete:
                continue
            cols.append((label, key))
        for col in cols:
            width = 20 if col[1] == "categories" else None
            table.add_column(col[0], key=col[1], width=width)
        
        # 启用隔行变色效果
        table.zebra_stripes = True
        
        # 标记表格已初始化
        self._table_initialized = True

        # 按权限禁用/隐藏按钮
        try:
            self._apply_permissions()
        except Exception:
            pass
        
        # 多用户模式检查：确保书架管理器设置正确的用户
        try:
            current_user = getattr(self.app, 'current_user', None)
            config_manager = getattr(self.app, 'config_manager', None)
            
            # 检查是否启用多用户模式
            multi_user_enabled = False
            if config_manager:
                config = config_manager.get_config()
                multi_user_enabled = config.get('advanced', {}).get('multi_user_enabled', False)
            
            if multi_user_enabled:
                # 多用户模式：必须设置当前用户
                if current_user:
                    user_id = current_user.get('id')
                    user_role = current_user.get('role', 'user')
                    self.bookshelf.set_current_user(user_id, user_role)
                    self.logger.debug(f"多用户模式：设置用户 ID={user_id}, 角色={user_role}")
                else:
                    # 多用户模式下必须有用户，否则清空数据
                    self.bookshelf.set_current_user(None, "user")
                    self.logger.warning("多用户模式：未找到当前用户，已清空用户设置")
            else:
                # 单用户模式：设置为超级管理员以查看所有书籍
                if current_user:
                    # 如果有用户信息，也设置为超级管理员
                    user_id = current_user.get('id')
                    self.bookshelf.set_current_user(user_id, "superadmin")
                    self.logger.debug(f"单用户模式：设置用户 ID={user_id} 为超级管理员")
                else:
                    # 单用户模式无用户时设置为超级管理员
                    self.bookshelf.set_current_user(None, "superadmin")
                    self.logger.debug("单用户模式：设置为超级管理员")
            
            # 初始化用户ID缓存
            self._last_user_id = current_user.get('id') if current_user else None
            
        except Exception as e:
            self.logger.warning(f"设置书架管理器用户失败: {e}")
        
        # 加载书籍数据
        self._load_books()
        
        # 初始化分页按钮状态
        self._update_pagination_buttons()
        
        # 设置数据表焦点，使其能够接收键盘事件
        table = self.query_one("#books-table", DataTable)
        table.focus()
        
        # 挂载后，后台为尚未索引的书籍补建全文搜索索引（幂等，仅在有未索引书籍时触发）
        self._ensure_search_index()
    
    @staticmethod
    def _display_width(text: str) -> int:
        """按终端显示宽度计算字符串（中文占 2 列）。"""
        return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)

    @classmethod
    def _truncate_for_cell(cls, text: str, max_width: int = 18) -> str:
        """按显示宽度截断，超出时用省略号。"""
        if not text or cls._display_width(text) <= max_width:
            return text
        suffix = "…"
        result: List[str] = []
        width = 0
        for ch in text:
            ch_width = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
            if width + ch_width + len(suffix) > max_width:
                break
            result.append(ch)
            width += ch_width
        return "".join(result).rstrip(" |,") + suffix

    @classmethod
    def _format_categories(cls, categories: Any) -> str:
        """分类以竖线分隔；超长部分截断，完整内容交给 tooltip。"""
        if isinstance(categories, str):
            values = [c.strip() for c in categories.split(",") if c.strip()]
        elif isinstance(categories, (list, tuple, set)):
            values = [str(c).strip() for c in categories if str(c).strip()]
        else:
            values = []
        return cls._truncate_for_cell(" | ".join(values))

    def _add_table_columns(self, table) -> None:
        """添加表格列定义"""
        # 根据权限过滤操作列
        can_read = getattr(self.app, "has_permission", lambda k: True)("bookshelf.read")
        can_view = getattr(self.app, "has_permission", lambda k: True)("bookshelf.view_file")
        can_delete = getattr(self.app, "has_permission", lambda k: True)("bookshelf.delete_book")
        
        cols = []
        for label, key in self.columns:
            if key == "read_action" and not can_read:
                continue
            if key == "browser_read_action" and not can_read:
                continue
            if key == "view_action" and not can_view:
                continue
            if key == "delete_action" and not can_delete:
                continue
            cols.append((label, key))
        
        for col in cols:
            width = 20 if col[1] == "categories" else None
            table.add_column(col[0], key=col[1], width=width)
        
        # 启用隔行变色效果
        table.zebra_stripes = True
    
    @staticmethod
    def _visible_column_keys(table) -> List[str]:
        """返回表格当前实际存在的列键（按添加顺序），用于保证 add_row 行值与列一一对应。"""
        keys = []
        try:
            for ck in table.columns.keys():
                keys.append(ck.value if hasattr(ck, "value") else str(ck))
        except Exception:
            pass
        return keys
    
    def _load_books(self, search_keyword: str = "", search_format: str = "all", search_author: str = "all", from_search: bool = False) -> None:
        """加载书籍数据
        
        Args:
            search_keyword: 搜索关键词
            search_format: 文件格式筛选
            search_author: 作者筛选
            from_search: 是否来自搜索操作（搜索时不设置表格焦点）
        """
        # 显示加载动画
        self._show_loading_animation(f"{get_global_i18n().t('book_on_loadding')}", progress=0)
        
        table = self.query_one("#books-table", DataTable)
        
        # 性能优化：检查是否只需要更新当前页数据（分页切换时）
        # T 键同类搜索使用精确键而非普通关键词；把模式并入缓存键，
        # 避免退出同类模式后仍复用上一次精确筛选结果。
        current_search_params = (
            f"{search_keyword}_{search_format}_{search_author}_"
            f"{getattr(self, '_similar_search_core', '')}_{self._filter_signature()}"
        )
        page_change_only = False

        # 如果搜索条件未改变且书籍数据已存在，只需更新分页
        # 除非：有自定义排序（_sort_column 不为 None）
        if (hasattr(self, '_last_search_params') and
            self._last_search_params == current_search_params and
            hasattr(self, '_all_books') and self._all_books):
            page_change_only = True

        if not page_change_only:
            # 完全清除表格数据，包括行键缓存
            table.clear(columns=True)
            # 重新添加列定义（因为columns=True会清除列）
            self._add_table_columns(table)
            
            # 性能优化：避免不必要的数据库重新加载
            # 只在真正需要刷新数据时重新加载书架
            force_reload = False
            if not hasattr(self, '_last_search_params') or self._last_search_params != current_search_params:
                force_reload = True
            
            try:
                # 多用户模式检查：确保用户权限和数据隔离
                current_user = getattr(self.app, 'current_user', None)
                config_manager = getattr(self.app, 'config_manager', None)
                
                # 检查是否启用多用户模式
                multi_user_enabled = False
                if config_manager:
                    config = config_manager.get_config()
                    multi_user_enabled = config.get('advanced', {}).get('multi_user_enabled', False)
                
                if multi_user_enabled:
                    # 多用户模式：必须设置当前用户
                    if current_user:
                        user_id = current_user.get('id')
                        user_role = current_user.get('role', 'user')
                        self.bookshelf.set_current_user(user_id, user_role)
                        self.logger.debug(f"多用户模式：设置用户 ID={user_id}, 角色={user_role}")
                    else:
                        # 多用户模式下必须有用户，否则清空数据
                        self.bookshelf.set_current_user(None, "user")
                        self.logger.warning("多用户模式：未找到当前用户，已清空用户设置")
                else:
                    # 单用户模式：设置为超级管理员以查看所有书籍
                    if current_user:
                        # 如果有用户信息，也设置为超级管理员
                        user_id = current_user.get('id')
                        self.bookshelf.set_current_user(user_id, "superadmin")
                        self.logger.debug(f"单用户模式：设置用户 ID={user_id} 为超级管理员")
                    else:
                        # 单用户模式无用户时设置为超级管理员
                        self.bookshelf.set_current_user(None, "superadmin")
                        self.logger.debug("单用户模式：设置为超级管理员")
                
                # 性能优化：只在真正需要时重新加载书架数据
                # 多用户模式下的特殊处理：用户切换时强制重新加载
                user_changed = False
                if hasattr(self, '_last_user_id'):
                    current_user_id = current_user.get('id') if current_user else None
                    if self._last_user_id != current_user_id:
                        user_changed = True
                        self.logger.debug(f"用户已切换：{self._last_user_id} -> {current_user_id}")
                
                # 更新用户ID缓存
                self._last_user_id = current_user.get('id') if current_user else None
                
                # 决定是否需要重新加载数据
                should_reload = force_reload or user_changed
                
                if should_reload:
                    self.bookshelf._load_books()
                    if user_changed:
                        self.logger.debug("书架数据已重新加载（用户切换）")
                    else:
                        self.logger.debug("书架数据已重新加载（搜索条件改变）")
                else:
                    self.logger.debug("使用缓存的书架数据（搜索条件和用户未改变）")
            except Exception as e:
                self.logger.warning(f"重新加载书架数据失败: {e}")
            
        # 缓存搜索参数
        self._last_search_params = current_search_params

        # 如果只是分页切换但有自定义排序，需要重新应用排序
        if page_change_only and self._sort_column is not None:
            # 核心概念：阅读进度 100% 的永远在最后面，无论什么排序方式
            not_completed_books = []
            completed_books = []

            for book in self._all_books:
                reading_info = self.bookshelf._reading_info_cache.get(book.path, {})
                progress = reading_info.get('reading_progress', 0)
                if progress >= 1.0:
                    completed_books.append(book)
                else:
                    not_completed_books.append(book)

            self.logger.debug(f"重新排序前 - 未完成: {len(not_completed_books)}, 已完成: {len(completed_books)}")

            # 预先获取阅读信息
            reading_info_cache = {}
            for book in not_completed_books + completed_books:
                reading_info = self.bookshelf.get_book_reading_info(book.path)
                reading_info_cache[book.path] = reading_info

            def get_sort_key(book):
                return self._get_sort_key_with_cache(book, self._sort_column, reading_info_cache)

            not_completed_books.sort(key=get_sort_key, reverse=self._sort_reverse)
            completed_books.sort(key=get_sort_key, reverse=self._sort_reverse)

            self._all_books = not_completed_books + completed_books

            self.logger.debug(f"重新应用排序: {self._sort_column}, 倒序: {self._sort_reverse}")
            if not_completed_books:
                self.logger.debug(f"未完成前3本: {[b.title[:15] for b in not_completed_books[:3]]}")
            if completed_books:
                self.logger.debug(f"已完成前3本: {[b.title[:15] for b in completed_books[:3]]}")
            self.logger.debug(f"合并后前3本: {[b.title[:15] for b in self._all_books[:3]]}")
            if len(self._all_books) > 3:
                self.logger.debug(f"合并后最后3本: {[b.title[:15] for b in self._all_books[-3:]]}")

        # 性能优化：使用缓存
        cache_key = self._get_cache_key()
        if not page_change_only:
            # 尝试从缓存获取数据
            cached_books = self._load_books_from_cache(cache_key)
            if cached_books is not None:
                filtered_books = cached_books
                self.logger.debug("使用缓存的书架数据")
                # 更新进度：缓存命中
                self._show_loading_animation(f"{get_global_i18n().t('book_on_loadding')}", progress=20)
                # 当使用缓存时，需要重新获取所有书籍用于筛选
                all_books = list(self.bookshelf.books.values())
            else:
                # 获取已经按用户权限过滤后的书籍进行搜索
                all_books = list(self.bookshelf.books.values())
                filtered_books = []
            
            # 支持多关键词搜索（逗号分隔，支持AND/OR逻辑）
            # 格式: "关键词1,关键词2" (OR逻辑) 或 "关键词1+关键词2" (AND逻辑)
            # 智能拆分：除逗号/加号外，书名中常见的连接符号（. - _ —— 空格 等）
            # 也会拆成独立词元并各自规范化，要求所有词元同时命中（AND），
            # 避免「三体.黑暗森林」被截断成「三体」后搜出一堆无关书。
            keywords = []
            search_logic = "or"  # 默认OR逻辑
            
            if search_keyword:
                if "+" in search_keyword:
                    # AND逻辑: 关键词1+关键词2
                    keywords = [k.strip() for k in search_keyword.split("+") if k.strip()]
                    search_logic = "and"
                else:
                    # OR逻辑: 关键词1,关键词2
                    keywords = [k.strip() for k in search_keyword.split(",") if k.strip()]
                    search_logic = "or"
                # 进一步按书名连接符号拆词元并规范化（空词元丢弃）。
                # 注意：这里必须用 normalize_search_keyword 而非 normalize_book_title——
                # 后者会删光标点（「小明，小红，小蓝的假日」→「小明小红小蓝的假日」），
                # 而字段侧 normalize_match_text 保留逗号，导致永远匹配不上。
                split_tokens = []
                for kw in keywords:
                    for tok in re.split(r'[\s.\-—－~～_·、]+', kw):
                        tok = tok.strip()
                        if not tok:
                            continue
                        norm = normalize_search_keyword(tok)
                        split_tokens.append(norm if norm else tok.lower())
                keywords = [t for t in split_tokens if t]
            
            # 处理search_format参数，确保正确处理NoSelection对象
            actual_search_format = "all"
            if search_format != "all" and search_format is not None:
                # 检查是否是空值或NoSelection对象
                if search_format == "" or (hasattr(search_format, 'value') and getattr(search_format, 'value', '') == ""):
                    actual_search_format = "all"
                else:
                    # 确保search_format是字符串类型
                    actual_search_format = str(search_format) if search_format else "all"
            
            # 处理search_author参数，确保正确处理NoSelection对象
            actual_search_author = "all"
            if search_author != "all" and search_author is not None:
                # 检查是否是空值或NoSelection对象
                if search_author == "" or (hasattr(search_author, 'value') and getattr(search_author, 'value', '') == ""):
                    actual_search_author = "all"
                else:
                    # 确保search_author是字符串类型
                    actual_search_author = str(search_author) if search_author else "all"
            
            # 数据完整性 / 阅读状态筛选（无作者、无标签、无文件等）
            library_condition = getattr(self, "_library_filter", None)
            has_library_condition = bool(
                library_condition and not library_condition.is_empty()
            )

            # T 键同类搜索：按规范化核心书名键精确匹配，只保留同一本书的其他章节。
            # 用键相等而非子串包含，避免短名（如「沉沦」）命中大量无关书。
            if getattr(self, '_similar_search_core', ''):
                core = self._similar_search_core
                filtered_books = [
                    b for b in all_books
                    if normalize_book_title(getattr(b, 'title', '') or '') == core
                ]
                self._show_loading_animation(f"{get_global_i18n().t('book_on_loadding')}", progress=60)
            # 性能优化：批量处理书籍筛选
            elif (actual_search_format == "all" and actual_search_author == "all"
                    and not keywords and not has_library_condition):
                # 没有搜索条件时，直接使用所有书籍
                filtered_books = all_books
                # 更新进度：筛选完成
                self._show_loading_animation(f"{get_global_i18n().t('book_on_loadding')}", progress=40)
            else:
                # 有搜索条件时进行筛选
                total_books = len(all_books)
                filtered_books = []
                # 搜索词/作者的归一化与书籍无关，循环外计算一次即可（原先每本书重复计算）
                normalized_keywords = [normalize_match_text(k) for k in keywords] if keywords else []
                normalized_author = (
                    normalize_match_text(actual_search_author)
                    if actual_search_author != "all" else ""
                )
                for i, book in enumerate(all_books):
                    # 更新筛选进度
                    if i % 10 == 0:  # 每10本书更新一次进度
                        progress = 40 + (i / total_books * 20)  # 40% - 60%
                        self._show_loading_animation(f"{get_global_i18n().t('book_on_loadding')}", progress=progress)
                    
                    # 检查文件格式
                    format_match = True
                    
                    if actual_search_format != "all":
                        # 书籍的format包含点号（如.txt），下拉框值没有点号（如txt）
                        book_format_without_dot = book.format.lower().lstrip('.')
                        format_match = book_format_without_dot == actual_search_format.lower()
                    
                    # 检查作者匹配（简繁 / 大小写统一后再比较）
                    author_match = True
                    if actual_search_author != "all":
                        author_match = normalize_match_text(book.author) == normalized_author
                    
                    # 检查关键词匹配
                    keyword_match = False
                    if format_match and author_match:
                        if keywords:
                            normalized_fields = (
                                normalize_match_text(getattr(book, 'title', '') or ''),
                                normalize_match_text(getattr(book, 'author', '') or ''),
                                normalize_match_text(getattr(book, 'pinyin', '') or ''),
                                normalize_match_text(getattr(book, 'tags', '') or ''),
                            )
                            matched = [
                                any(k and k in field for field in normalized_fields)
                                for k in normalized_keywords
                            ]
                            keyword_match = all(matched) if search_logic == "and" else any(matched)
                        else:
                            # 没有关键词时，只按格式和作者筛选
                            keyword_match = True
                    
                    condition_match = True
                    if has_library_condition and keyword_match and author_match and format_match:
                        condition_match = matches_book(
                            book,
                            library_condition,
                            reading_info_getter=self.bookshelf.get_book_reading_info,
                        )

                    if keyword_match and author_match and format_match and condition_match:
                        filtered_books.append(book)
            
            # 更新进度：排序开始
            self._show_loading_animation(f"{get_global_i18n().t('book_on_loadding')}", progress=60)

            # 对筛选后的书籍进行排序
            # 核心概念：阅读进度 100% 的永远在最后面，无论什么排序方式
            # 先分组：未完成和已完成
            not_completed_books = []
            completed_books = []

            for book in filtered_books:
                reading_info = self.bookshelf._reading_info_cache.get(book.path, {})
                progress = reading_info.get('reading_progress', 0)
                # self.logger.debug(f"书籍: {book.title[:20]}, 进度: {progress}")
                if progress >= 1.0:
                    completed_books.append(book)
                else:
                    not_completed_books.append(book)

            self.logger.debug(f"未完成: {len(not_completed_books)}, 已完成: {len(completed_books)}")

            # 根据选择的排序字段对两组分别排序
            if self._sort_column is not None:
                # 用户点击了表头，使用自定义排序
                # 预先获取阅读信息，避免在排序时重复查询
                reading_info_cache = {}
                for book in not_completed_books + completed_books:
                    reading_info = self.bookshelf.get_book_reading_info(book.path)
                    reading_info_cache[book.path] = reading_info

                def get_sort_key(book):
                    return self._get_sort_key_with_cache(book, self._sort_column, reading_info_cache)

                not_completed_books.sort(key=get_sort_key, reverse=self._sort_reverse)
                completed_books.sort(key=get_sort_key, reverse=self._sort_reverse)

                self.logger.debug(f"排序字段: {self._sort_column}, 倒序: {self._sort_reverse}")
                if not_completed_books:
                    self.logger.debug(f"未完成前3本: {[b.title[:15] for b in not_completed_books[:3]]}")
                if completed_books:
                    self.logger.debug(f"已完成前3本: {[b.title[:15] for b in completed_books[:3]]}")
            else:
                # 默认按最后阅读时间排序
                not_completed_books.sort(key=lambda book: self.bookshelf._reading_info_cache.get(book.path, {}).get('last_read_date', ""), reverse=True)
                completed_books.sort(key=lambda book: self.bookshelf._reading_info_cache.get(book.path, {}).get('last_read_date', ""), reverse=True)

            # 合并：未完成在前，已完成在后
            self._all_books = not_completed_books + completed_books

            self.logger.debug(f"合并后前3本: {[b.title[:15] for b in self._all_books[:3]]}")
            if len(self._all_books) > 3:
                self.logger.debug(f"合并后最后3本: {[b.title[:15] for b in self._all_books[-3:]]}")
        
        # 计算总页数
        self._total_pages = max(1, (len(self._all_books) + self._books_per_page - 1) // self._books_per_page)
        self._current_page = min(self._current_page, self._total_pages)
        
        # 获取当前页的书籍
        start_index = (self._current_page - 1) * self._books_per_page
        end_index = min(start_index + self._books_per_page, len(self._all_books))
        current_page_books = self._all_books[start_index:end_index]
        
        # 每次加载都要重新创建映射，确保行键正确
        self._book_index_mapping = {}
        self._row_key_mapping = {}

        # 性能优化：直接使用书架缓存的阅读信息，避免重复查询数据库
        reading_info_cache = {}
        for book in current_page_books:
            # 从书架缓存中获取阅读信息，避免重复查询数据库
            reading_info = self.bookshelf._reading_info_cache.get(book.path, {})
            reading_info_cache[book.path] = reading_info
        
        # 清空当前页的数据，但保留列
        if page_change_only:
            # 只清除行数据，保留列定义
            table.clear()
        else:
            # 非页面切换时，确保列已正确设置
            table.clear(columns=True)
            self._add_table_columns(table)

        # 分类单元格的完整内容提示（与按钮快捷键 tooltip 共用同一机制）
        table._cell_tooltips = {}
        
        # 准备虚拟滚动数据
        virtual_data = []
        for index, book in enumerate(current_page_books):
            # 计算全局索引（从1开始）
            global_index = start_index + index + 1
            # 存储序号到路径的映射
            self._book_index_mapping[str(global_index)] = book.path
            # 存储行键到路径的映射
            row_key = f"{book.path}_{global_index}"
            self._row_key_mapping[row_key] = book.path
            
            # 从缓存中获取阅读信息
            reading_info = reading_info_cache.get(book.path, {})
            last_read = reading_info.get('last_read_date') or ""
            # 数据库中存储的是小数(0-1),需要乘以100转换为百分比显示
            progress = reading_info.get('reading_progress', 0) * 100
            
            # 格式化标签显示（直接显示逗号分隔的字符串）
            tags_display = book.tags if book.tags else ""

            # 分类：竖线分隔，超长截断；完整内容放入单元格 tooltip
            categories_full = " | ".join(
                c.strip() for c in (getattr(book, "categories", []) or []) if str(c).strip()
            )
            if categories_full:
                table._cell_tooltips[(row_key, "categories")] = categories_full
            categories_display = self._format_categories(categories_full)
            
            # 如果文件不存在，在标题前添加标记
            display_title = book.title
            if getattr(book, 'file_not_found', False):
                display_title = f"[🈚] {book.title}"
            
            # 添加基础列数据
            from src.utils.file_utils import FileUtils
            size_display = FileUtils.format_file_size(book.file_size) if hasattr(book, 'file_size') and book.file_size else ""
            
            # 构建行数据
            row_data = {
                'id': str(global_index),  # 添加ID列显示全局索引
                'title': display_title,
                'author': book.author,
                'format': book.format.upper(),
                'size': size_display,
                'last_read': last_read,
                'progress': f"{progress:.1f}%",
                'tags': tags_display,
                'categories': categories_display,
                'categories_action': f"[{get_global_i18n().t('common.set_categories')}]",
                'read_action': '',
                'browser_read_action': '',
                'view_action': '',
                'rename_action': '',
                'preview_action': '',
                'delete_action': '',
                'details_action': f"[{get_global_i18n().t('book_details.view_details')}]",
                '_row_key': row_key,  # 添加行键信息用于虚拟滚动组件
                '_global_index': global_index  # 添加全局索引用于显示
            }
            
            # 根据权限设置操作按钮
            if getattr(self.app, "has_permission", lambda k: True)("bookshelf.read") and not getattr(book, 'file_not_found', False):
                row_data['read_action'] = f"[{get_global_i18n().t('common.read')}]"
                row_data['browser_read_action'] = f"[{get_global_i18n().t('common.browser')}]"
            
            if getattr(self.app, "has_permission", lambda k: True)("bookshelf.view_file") and not getattr(book, 'file_not_found', False):
                row_data['view_action'] = f"[{get_global_i18n().t('common.view_file')}]"
            
            if not getattr(book, 'file_not_found', False):
                row_data['rename_action'] = f"[{get_global_i18n().t('common.rename')}]"
                row_data['preview_action'] = f"[{get_global_i18n().t('common.preview')}]"
            
            if getattr(self.app, "has_permission", lambda k: True)("bookshelf.delete_book"):
                row_data['delete_action'] = f"[{get_global_i18n().t('common.delete')}]"
            
            virtual_data.append(row_data)
        
        # 填充表格数据
        table.clear()
        for row_data in virtual_data:
            table.add_row(
                *[row_data[k] for k in self._visible_column_keys(table)],
                key=row_data['_row_key']
            )
        
        # 更新书籍统计信息
        self._update_books_stats(self._all_books)
        
        # 更新分页信息显示
        self._update_pagination_info()
        
        # 性能优化：保存数据到缓存
        if not page_change_only:
            self._save_books_to_cache(cache_key, self._all_books)
        
        # 更新分页按钮状态
        self._update_pagination_buttons()
        
        # 隐藏加载动画
        self._hide_loading_animation()
    
    def _update_books_stats(self, books: List[Book]) -> None:
        """更新书籍统计信息"""
        try:
            # 统计总数和各格式数量
            total_count = len(books)
            format_counts = {}
            
            for book in books:
                format_name = book.format.upper()
                format_counts[format_name] = format_counts.get(format_name, 0) + 1
            
            # 构建统计信息文本
            stats_text = get_global_i18n().t("bookshelf.total_books", count=total_count)
            
            # 添加筛选状态信息
            filter_conditions = []
            if self._search_keyword:
                filter_conditions.append(f"关键词: {self._search_keyword}")
            if self._search_format != "all":
                filter_conditions.append(f"格式: {self._search_format.upper()}")
            if self._search_author != "all":
                filter_conditions.append(f"作者: {self._search_author}")
            
            if filter_conditions:
                stats_text += f" [筛选: {' + '.join(filter_conditions)}]"
            
            if format_counts:
                format_parts = []
                for format_name, count in sorted(format_counts.items()):
                    format_parts.append(f"{format_name}: {count}{get_global_i18n().t('bookshelf.books')}")
                
                if format_parts:
                    stats_text += " (" + ", ".join(format_parts) + ")"
            
            # 更新显示
            stats_label = self.query_one("#books-stats-label", Label)
            stats_label.update(stats_text)
            
        except Exception as e:
            logger.error(get_global_i18n().t('update_stats_failed', error=str(e)))
    
    def _update_pagination_info(self) -> None:
        """更新分页信息显示"""
        try:
            # 更新分页信息到统计标签
            stats_label = self.query_one("#books-stats-label", Label)
            
            # 安全地获取当前显示的文本内容
            # 由于Textual的Label组件没有renderable属性，我们直接构建新的文本
            # 从统计信息重新构建，而不是尝试从Label中读取
            total_count = len(self._all_books)
            format_counts = {}
            
            for book in self._all_books:
                format_name = book.format.upper()
                format_counts[format_name] = format_counts.get(format_name, 0) + 1
            
            # 构建统计信息文本
            stats_text = get_global_i18n().t("bookshelf.total_books", count=total_count)
            
            if format_counts:
                format_parts = []
                for format_name, count in sorted(format_counts.items()):
                    format_parts.append(f"{format_name}: {count}{get_global_i18n().t('bookshelf.books')}")
                
                if format_parts:
                    stats_text += " (" + ", ".join(format_parts) + ")"
            
            # 添加分页信息
            pagination_info = f" | {get_global_i18n().t('bookshelf.page_info', page=self._current_page, total_pages=self._total_pages, total_books=total_count)}"
            stats_label.update(stats_text + pagination_info)
            
        except Exception as e:
            logger.error(f"更新分页信息失败: {e}")
    
    def _refresh_bookshelf(self) -> None:
        """刷新书架内容"""
        self.logger.info("刷新书架内容")
        # 重置到第一页
        self._current_page = 1
        # 重新加载书籍数据（保持当前搜索条件）
        self._load_books(self._search_keyword, self._search_format, self._search_author)
        # 显示刷新成功的提示
        self.notify(get_global_i18n().t("bookshelf.refresh_success"))
    
    def _perform_search(self) -> None:
        """执行搜索操作"""
        # 用户手动搜索时退出 T 键的同类精确匹配模式
        self._similar_search_core = ""
        # 获取搜索输入框和格式筛选器的值
        search_input = self.query_one("#bookshelf-search-input", Input)
        format_filter = self.query_one("#bookshelf-format-filter", Select)
        author_filter = self.query_one("#bookshelf-source-filter", Select)
        
        # 更新搜索状态
        raw_keyword = search_input.value or ""
        
        # 检查智能搜索开关状态
        smart_search_enabled = True  # 默认开启
        try:
            smart_search_switch = self.query_one("#bookshelf-smart-search-switch", Switch)
            smart_search_enabled = smart_search_switch.value
        except Exception:
            pass
        
        # 根据开关决定是否自动清理书名
        if raw_keyword.strip():
            if smart_search_enabled:
                normalized_keyword = normalize_search_keyword(raw_keyword.strip())
                if normalized_keyword and len(normalized_keyword) >= 1:
                    self._search_keyword = raw_keyword  # 显示原始关键词用于UI展示/历史记录
                    self._normalized_search_keyword = normalized_keyword  # 规范化后的关键词用于实际搜索
                    logger.debug(f"[智能搜索]书架搜索词规范化: '{raw_keyword}' -> '{normalized_keyword}'")
                else:
                    self._search_keyword = raw_keyword
                    self._normalized_search_keyword = raw_keyword
                    logger.debug(f"[智能搜索]书架搜索词规范化结果过短，使用原始词: '{raw_keyword}'")
            else:
                # 关闭智能搜索时直接使用原始输入
                self._search_keyword = raw_keyword
                self._normalized_search_keyword = raw_keyword
                logger.debug(f"[普通搜索]使用原始词: '{raw_keyword}'")
        else:
            self._search_keyword = ""
            self._normalized_search_keyword = ""
        
        # 记录搜索历史（非空关键词）
        if self._search_keyword and self._search_keyword not in self._search_history:
            # 添加到搜索历史
            self._search_history.insert(0, self._search_keyword)
        # 限制搜索历史数量
        if len(self._search_history) > self._max_search_history:
            self._search_history = self._search_history[:self._max_search_history]
        
        # 处理下拉框值，确保正确处理NoSelection对象和_BLANK值
        format_value = format_filter.value
        if (format_value is None or 
            format_value == "" or 
            (hasattr(format_value, 'value') and getattr(format_value, 'value', '') == "") or
            (hasattr(format_value, 'is_blank') and getattr(format_value, 'is_blank', False)) or
            str(format_value) == 'Select.BLANK'):
            self._search_format = "all"
        else:
            # 确保format_value是字符串类型
            self._search_format = str(format_value) if format_value else "all"
        
        author_value = author_filter.value
        if (author_value is None or 
            author_value == "" or 
            (hasattr(author_value, 'value') and getattr(author_value, 'value', '') == "") or
            (hasattr(author_value, 'is_blank') and getattr(author_value, 'is_blank', False)) or
            str(author_value) == 'Select.BLANK'):
            self._search_author = "all"
        else:
            # 确保author_value是字符串类型
            self._search_author = str(author_value) if author_value else "all"

        # 高级筛选条件（self._library_filter）仅由「筛选」对话框设置，
        # 此处不再受下拉框影响，直接沿用上次确定的值。

        # 重置到第一页
        self._current_page = 1
        
        # 重新加载书籍数据（应用搜索条件）
        # 使用规范化后的关键词进行实际搜索
        search_key_to_use = getattr(self, '_normalized_search_keyword', self._search_keyword) or self._search_keyword
        self._load_books(search_key_to_use, self._search_format, self._search_author, from_search=True)
        
        # 显示搜索结果的提示
        search_conditions = []
        if self._search_keyword:
            search_conditions.append(f"关键词: {self._search_keyword}")
        if self._search_format != "all":
            search_conditions.append(f"格式: {self._search_format.upper()}")
        if self._search_author != "all":
            search_conditions.append(f"作者: {self._search_author}")
        if self._library_filter and not self._library_filter.is_empty():
            search_conditions.append(f"筛选: {self._library_filter.describe()}")
            self.notify(
                get_global_i18n().t(
                    "library_filter.active", name=self._library_filter.describe()
                ),
                severity="information",
            )
            if not self._all_books:
                self.notify(get_global_i18n().t("library_filter.no_result"),
                            severity="warning")

        # if search_conditions:
        #     condition_text = "，".join(search_conditions)
        #     self.notify(
        #         f"{condition_text} - {get_global_i18n().t('search.results_found', count=len(self._all_books))}",
        #         severity="information"
        #     )

    def _get_books(self) -> None:
        """获取书籍列表"""
        self.logger.info("获取书籍列表")
        
        # 检查权限
        if not getattr(self.app, "has_permission", lambda k: True)("bookshelf.get_books"):
            self.notify(get_global_i18n().t("bookshelf.np_get_books"), severity="warning")
            return
        
        # 获取书籍列表
        self.app.push_screen("get_books")  # 打开获取书籍页面
    
    def _show_file_explorer(self) -> None:
        """显示文件资源管理器"""
        self.logger.info("打开文件资源管理器")
        # 导入文件资源管理器屏幕
        from src.ui.screens.file_explorer_screen import FileExplorerScreen
        # 打开文件资源管理器
        file_explorer_screen = FileExplorerScreen(
            self.theme_manager,
            self.bookshelf,
            self.statistics_manager
        )
        self.app.push_screen(file_explorer_screen)
    
    # def _has_permission(self, permission_key: str) -> bool:
    #     """检查权限"""
    #     try:
    #         from src.core.database_manager import DatabaseManager
    #         db_manager = DatabaseManager()
            
    #         # 获取当前用户ID和角色
    #         current_user_id = getattr(self.app, 'current_user_id', None)
    #         current_user = getattr(self.app, 'current_user', {})
    #         user_role = current_user.get('role') if current_user else None
            
    #         if current_user_id is None:
    #             # 如果没有当前用户，检查是否是多用户模式
    #             if not getattr(self.app, 'multi_user_enabled', False):
    #                 # 单用户模式默认允许所有权限
    #                 return True
    #             else:
    #                 # 多用户模式但没有当前用户，默认拒绝
    #                 return False
            
    #         return db_manager.has_permission(current_user_id, permission_key, user_role)
    #     except Exception as e:
    #         logger.error(f"检查权限失败: {e}")
    #         return True  # 出错时默认允许
    
    def on_button_pressed(self, event: Button.Pressed) -> None:
        """
        按钮按下时的回调
        
        Args:
            event: 按钮按下事件
        """
        if event.button.id == "add-book-btn":
            if getattr(self.app, "has_permission", lambda k: True)("bookshelf.add_book"):
                self._show_add_book_dialog()
            else:
                self.notify(get_global_i18n().t("bookshelf.np_add_books"), severity="warning")
        elif event.button.id == "scan-directory-btn":
            if getattr(self.app, "has_permission", lambda k: True)("bookshelf.scan_directory"):
                self._show_scan_directory_dialog()
            else:
                self.notify(get_global_i18n().t("bookshelf.np_scan_directory"), severity="warning")
        elif event.button.id == "back-btn":
            self.app.pop_screen()
        elif event.button.id == "search-btn":
            if getattr(self.app, "has_permission", lambda k: True)("bookshelf.read"):
                self._show_search_dialog()
            else:
                self.notify(get_global_i18n().t("bookshelf.np_search"), severity="warning")
        elif event.button.id == "sort-btn":
            if getattr(self.app, "has_permission", lambda k: True)("bookshelf.read"):
                self._show_sort_menu()
            else:
                self.notify(get_global_i18n().t("bookshelf.np_sort"), severity="warning")
        elif event.button.id == "batch-ops-btn":
            if getattr(self.app, "has_permission", lambda k: True)("bookshelf.delete_book"):
                self._show_batch_ops_menu()
            else:
                self.notify(get_global_i18n().t("bookshelf.np_opts"), severity="warning")
        elif event.button.id == "recycle-bin-btn":
            self._show_recycle_bin()
        elif event.button.id == "filter-btn":
            self._show_library_filter()
        elif event.button.id == "similar-books-btn":
            self._show_similar_books()
        elif event.button.id == "refresh-btn":
            if getattr(self.app, "has_permission", lambda k: True)("bookshelf.read"):
                self._refresh_bookshelf()
            else:
                self.notify(get_global_i18n().t("bookshelf.np_refresh"), severity="warning")
        elif event.button.id == "get-books-btn":
            if getattr(self.app, "has_permission", lambda k: True)("bookshelf.get_books"):
                self._get_books()
            else:
                self.notify(get_global_i18n().t("bookshelf.np_get_books"), severity="warning")
        
        # 分页导航按钮处理
        elif event.button.id == "first-page-btn":
            self._go_to_first_page()
        elif event.button.id == "prev-page-btn":
            self._go_to_prev_page()
        elif event.button.id == "next-page-btn":
            self._go_to_next_page()
        elif event.button.id == "last-page-btn":
            self._go_to_last_page()
        elif event.button.id == "jump-page-btn":
            self._show_jump_dialog()
        elif event.button.id == "bookshelf-search-btn":
            # 点击搜索按钮后触发搜索
            self._perform_search()
    
    def on_input_submitted(self, event: Input.Submitted) -> None:
        """搜索输入框内按回车时触发搜索"""
        if event.input.id == "bookshelf-search-input":
            self._perform_search()
    
    def on_select_changed(self, event) -> None:
        """下拉框选择变化时的回调"""
        if event.select.id == "bookshelf-format-filter" :
            # 文件格式选择变化时立即执行搜索
            self._perform_search()
        if event.select.id == "bookshelf-source-filter" :
            logger.info("来源下拉框选择变化")
            self._perform_search()
        
        # 处理排序选择变化
        if event.select.id in ["sort-key-radio", "sort-order-radio"]:
            self._perform_sort_from_select()
    
    def _focus_search_input(self) -> None:
        """将焦点设置回搜索框"""
        try:
            search_input = self.query_one("#bookshelf-search-input", Input)
            search_input.focus()
        except Exception as e:
            logger.debug(f"设置搜索框焦点失败: {e}")
    
    def _perform_sort_from_select(self) -> None:
        """根据Select组件的选择执行排序"""
        try:
            # 获取排序字段选择
            sort_key_select = self.query_one("#sort-key-radio", Select)
            sort_key = sort_key_select.value

            # 获取排序顺序选择
            sort_order_select = self.query_one("#sort-order-radio", Select)
            sort_order = sort_order_select.value

            # 转换排序顺序
            reverse = sort_order == "desc"

            # 映射字段名
            key_mapping = {
                "book_name": "title",
                "author": "author",
                "add_date": "add_date",
                "last_read": "last_read_date",
                "progress": "progress",
                "file_size": "file_size"
            }

            actual_sort_key = key_mapping.get(sort_key, "title")

            # 保存排序配置
            self._sort_column = actual_sort_key
            self._sort_reverse = reverse

            # 对当前书籍列表进行排序（保持搜索条件）
            # 核心概念：阅读进度 100% 的永远在最后面，无论什么排序方式
            not_completed_books = []
            completed_books = []

            for book in self._all_books:
                reading_info = self.bookshelf._reading_info_cache.get(book.path, {})
                progress = reading_info.get('reading_progress', 0)
                if progress >= 1.0:
                    completed_books.append(book)
                else:
                    not_completed_books.append(book)

            self.logger.debug(f"排序前 - 未完成: {len(not_completed_books)}, 已完成: {len(completed_books)}")

            # 预先获取阅读信息
            reading_info_cache = {}
            for book in not_completed_books + completed_books:
                reading_info = self.bookshelf.get_book_reading_info(book.path)
                reading_info_cache[book.path] = reading_info

            def get_sort_key(book):
                return self._get_sort_key_with_cache(book, self._sort_column, reading_info_cache)

            not_completed_books.sort(key=get_sort_key, reverse=self._sort_reverse)
            completed_books.sort(key=get_sort_key, reverse=self._sort_reverse)

            # 合并：未完成在前，已完成在后
            self._all_books = not_completed_books + completed_books

            self.logger.debug(f"排序后 - 总计: {len(self._all_books)}, 排序字段: {self._sort_column}, 倒序: {self._sort_reverse}")
            if not_completed_books:
                self.logger.debug(f"未完成前3本: {[b.title[:15] for b in not_completed_books[:3]]}")
            if completed_books:
                self.logger.debug(f"已完成前3本: {[b.title[:15] for b in completed_books[:3]]}")

            # 重新计算分页信息
            self._total_pages = max(1, (len(self._all_books) + self._books_per_page - 1) // self._books_per_page)
            # 回到第一页
            self._current_page = 1

            # 刷新表格显示（只显示当前页的数据）
            self._load_current_page(from_search=False)
            
            # 更新分页控件状态
            self._update_pagination_controls()
            
            # 获取显示文本
            sort_key_display = ""
            for option in sort_key_select._options:
                if option[1] == sort_key:
                    sort_key_display = str(option[0])
                    break
            
            # 显示通知
            order_text = get_global_i18n().t("sort.descending") if reverse else get_global_i18n().t("sort.ascending")
            self.notify(f"{get_global_i18n().t('sort.sorted_by')} {sort_key_display} ({order_text})")
            
        except Exception as e:
            logger.error(f"排序失败: {e}")
            self.notify(get_global_i18n().t("sort.sort_failed"), severity="error")
    
    def _load_current_page(self, page_change_only: bool = False, from_search: bool = False) -> None:
        """加载当前页的书籍数据
        
        Args:
            page_change_only: 是否仅更改页面（不需要重新加载数据）
            from_search: 是否来自搜索操作（搜索时不设置表格焦点）
        """
        try:
            table = self.query_one("#books-table", DataTable)

            # 每次加载页面都用最新 _all_books 重算总页数，
            # 避免挂载时数据未就绪导致 _total_pages 过时（卡在第一页末行）。
            self._recompute_total_pages()

            # 获取当前页的书籍
            start_index = (self._current_page - 1) * self._books_per_page
            end_index = min(start_index + self._books_per_page, len(self._all_books))
            current_page_books = self._all_books[start_index:end_index]
            
            # 每次加载都要重新创建映射，确保行键正确
            self._book_index_mapping = {}
            self._row_key_mapping = {}
            
            # 性能优化：批量处理阅读历史信息
            reading_info_cache = {}
            for book in current_page_books:
                reading_info = self.bookshelf.get_book_reading_info(book.path)
                reading_info_cache[book.path] = reading_info
            
            # 清空当前页的数据，但保留列
            if page_change_only:
                # 只清除行数据，保留列定义
                table.clear()
            else:
                # 非页面切换时，确保列已正确设置
                table.clear(columns=True)
                self._add_table_columns(table)

            table._cell_tooltips = {}
            
            # 准备虚拟滚动数据
            virtual_data = []
            for index, book in enumerate(current_page_books):
                # 计算全局索引（从1开始）
                global_index = start_index + index + 1
                # 存储序号到路径的映射
                self._book_index_mapping[str(global_index)] = book.path
                # 存储行键到路径的映射
                row_key = f"{book.path}_{global_index}"
                self._row_key_mapping[row_key] = book.path
                
                # 从缓存中获取阅读信息
                reading_info = reading_info_cache.get(book.path, {})
                last_read = reading_info.get('last_read_date') or ""
                # 数据库中存储的是小数(0-1),需要乘以100转换为百分比显示
                progress = reading_info.get('reading_progress', 0) * 100
                
                # 格式化标签显示（直接显示逗号分隔的字符串）
                tags_display = book.tags if book.tags else ""

                # 分类：竖线分隔，超长截断；完整内容放入单元格 tooltip
                categories_full = " | ".join(
                    c.strip() for c in (getattr(book, "categories", []) or []) if str(c).strip()
                )
                if categories_full:
                    table._cell_tooltips[(row_key, "categories")] = categories_full
                categories_display = self._format_categories(categories_full)
                
                # 添加操作按钮
                # 文件不存在时，不显示阅读、浏览器阅读、查看文件、重命名、预览按钮
                if getattr(book, 'file_not_found', False):
                    read_button = ""
                    browser_read_button = ""
                    view_file_button = ""
                    rename_button = ""
                    preview_button = ""
                    delete_button = f"[{get_global_i18n().t('common.delete')}]"
                else:
                    read_button = f"[{get_global_i18n().t('common.read')}]"
                    browser_read_button = f"[{get_global_i18n().t('common.browser')}]"
                    view_file_button = f"[{get_global_i18n().t('common.view_file')}]"
                    rename_button = f"[{get_global_i18n().t('common.rename')}]"
                    preview_button = f"[{get_global_i18n().t('common.preview')}]"
                    delete_button = f"[{get_global_i18n().t('common.delete')}]"
                # 查看详情按钮（只读，始终显示）
                details_button = f"[{get_global_i18n().t('book_details.view_details')}]"
                
                # 如果文件不存在，在标题前添加标记
                display_title = book.title
                if getattr(book, 'file_not_found', False):
                    display_title = f"[书籍文件不存在] {book.title}"
                
                # 格式化文件大小显示
                from src.utils.file_utils import FileUtils
                size_display = FileUtils.format_file_size(book.file_size) if hasattr(book, 'file_size') and book.file_size else ""
                
                # 以「列键 -> 值」字典构建整行数据，再按表格实际存在的列顺序取值，
                # 这样即使按权限过滤了部分操作列也能保证行值与列一一对应。
                row_data = {
                    "id": str(global_index),
                    "title": display_title,
                    "author": book.author,
                    "format": book.format.upper(),
                    "size": size_display,
                    "last_read": last_read,
                    "progress": f"{progress:.1f}%",
                    "tags": tags_display,
                    "categories": categories_display,
                    "categories_action": f"[{get_global_i18n().t('common.set_categories')}]",
                    "read_action": read_button,
                    "browser_read_action": browser_read_button,
                    "view_action": view_file_button,
                    "rename_action": rename_button,
                    "preview_action": preview_button,
                    "delete_action": delete_button,
                    "details_action": details_button,
                }
                table.add_row(
                    *[row_data[k] for k in self._visible_column_keys(table)],
                    key=f"{book.path}_{global_index}"  # 使用唯一的key，避免重复（book.path + 索引）
                )
            
            # 只有在不是来自搜索时才设置表格焦点
            if not from_search:
                table.focus()

            # 边界翻页后，将光标定位到新页首行/末行（兼容行坐标异步刷新，带重试）。
            pending = getattr(self, "_pending_page_cursor", None)
            if pending is not None:
                self._pending_page_cursor = None
                try:
                    PagingDataTable.move_pending(table, pending, len(current_page_books), self.app)
                except Exception:
                    pass

        except Exception as e:
            logger.error(f"加载当前页失败: {e}")
            self.notify("加载当前页失败", severity="error")
    
    def _update_pagination_controls(self) -> None:
        """更新分页控件状态"""
        try:
            # 更新分页按钮状态
            first_btn = self.query_one("#first-page-btn", Button)
            prev_btn = self.query_one("#prev-page-btn", Button)
            next_btn = self.query_one("#next-page-btn", Button)
            last_btn = self.query_one("#last-page-btn", Button)
            
            first_btn.disabled = self._current_page <= 1
            prev_btn.disabled = self._current_page <= 1
            next_btn.disabled = self._current_page >= self._total_pages
            last_btn.disabled = self._current_page >= self._total_pages
            
            # 更新页面信息标签
            page_label = self.query_one("#page-info", Label)
            page_label.update(get_global_i18n().t('bookshelf.page_info', page=self._current_page, total_pages=self._total_pages, total_books=len(self._all_books)))
            
        except Exception as e:
            logger.error(f"更新分页控件失败: {e}")
    
    def _refresh_books_table(self, books: List[Book], from_search: bool = False) -> None:
        """刷新书籍表格显示（已弃用，使用_load_current_page）
        
        Args:
            books: 书籍列表
            from_search: 是否来自搜索操作（搜索时不设置表格焦点）
        """
        # 为了兼容性保留此方法，但实际使用_load_current_page
        self._all_books = books
        self._load_current_page(from_search=from_search)
    
    @on(DataTable.HeaderSelected, "#books-table")
    def on_data_table_header_selected(self, event: DataTable.HeaderSelected) -> None:
        """数据表格表头点击事件 - 处理排序"""
        try:
            column_key = event.column_key.value or ""

            self.logger.debug(f"表头点击事件: column={column_key}")

            # 只对特定列进行排序：ID、标题、作者、格式、大小、最后阅读时间、进度、标签
            sortable_columns = ["id", "title", "author", "format", "size", "last_read", "progress", "tags"]

            if column_key in sortable_columns:
                # 切换排序方向
                if self._sort_column == column_key:
                    self._sort_reverse = not self._sort_reverse
                else:
                    self._sort_column = column_key
                    self._sort_reverse = True  # 新列默认倒序

                # 重新加载表格显示（会在 _load_books 中应用排序）
                self._load_books(self._search_keyword, self._search_format, self._search_author)

                # 显示排序提示
                sort_direction = get_global_i18n().t('common.desc') if self._sort_reverse else get_global_i18n().t('common.asc')
                column_names = {
                    "id": "ID",
                    "title": get_global_i18n().t('common.book_name'),
                    "author": get_global_i18n().t('common.author'),
                    "format": get_global_i18n().t('common.format'),
                    "size": get_global_i18n().t('common.size'),
                    "last_read": get_global_i18n().t('bookshelf.last_read'),
                    "progress": get_global_i18n().t('common.progress'),
                    "tags": get_global_i18n().t('common.tag')
                }
                column_name = column_names.get(column_key, column_key)
                self.notify(f"Sort by {column_name} {sort_direction}", severity="information")

        except Exception as e:
            self.logger.error(f"表头点击事件处理失败: {e}")

    def _get_sort_key_with_cache(self, book: Book, column_key: str, reading_info_cache: Dict[str, Dict[str, Any]]) -> Any:
        """获取书籍的排序键值（使用缓存的阅读信息）

        Args:
            book: 书籍对象
            column_key: 排序的列键
            reading_info_cache: 阅读信息缓存

        Returns:
            排序键值
        """
        if column_key == "id":
            # ID排序，使用路径作为唯一标识
            return book.path or ""
        elif column_key == "title":
            # 标题排序
            return book.title or ""
        elif column_key == "author":
            # 作者排序
            return book.author or ""
        elif column_key == "format":
            # 格式排序，转换为小写进行比较
            return book.format.lower() if book.format else ""
        elif column_key == "size":
            # 大小排序，使用原始字节数
            return book.size or 0
        elif column_key == "file_size":
            # 文件大小排序，使用原始字节数
            return getattr(book, 'file_size', 0) or 0
        elif column_key == "last_read" or column_key == "last_read_date":
            # 最后阅读时间排序
            from datetime import datetime
            try:
                reading_info = reading_info_cache.get(book.path, {})
                last_read = reading_info.get('last_read_date') or ""
                if last_read:
                    return datetime.fromisoformat(last_read)
                else:
                    return datetime.min
            except:
                return datetime.min
        elif column_key == "progress":
            # 进度排序，从阅读信息中获取
            try:
                reading_info = reading_info_cache.get(book.path, {})
                return reading_info.get('reading_progress', 0) or 0
            except:
                return 0.0
        elif column_key == "tags":
            # 标签排序
            return book.tags or ""
        elif column_key == "categories":
            # 分类排序
            return " | ".join(getattr(book, "categories", []) or [])
        elif column_key == "add_date":
            # 添加日期排序
            from datetime import datetime
            try:
                if hasattr(book, 'add_date') and book.add_date:
                    return datetime.fromisoformat(book.add_date)
                else:
                    return datetime.min
            except:
                return datetime.min
        # 默认返回空字符串，避免None导致的比较错误
        return ""

    @on(DataTable.CellSelected, "#books-table")
    def on_data_table_cell_selected(self, event: DataTable.CellSelected) -> None:
        """
        数据表单元格选择时的回调 - 支持点击筛选和操作按钮
        
        Args:
            event: 单元格选择事件
        """
        self.logger.debug(f"单元格选择事件触发: {event}")
        
        try:
            # 检查是否点击了操作按钮列
            if hasattr(event, 'coordinate'):
                column_key = event.coordinate.column
                row_index = event.coordinate.row
                
                self.logger.debug(f"点击的列: {column_key}, 行: {row_index}")
                
                # 获取当前页的数据
                start_index = (self._current_page - 1) * self._books_per_page
                if row_index is not None and row_index < len(self._all_books) - start_index:
                    book = self._all_books[start_index + row_index]
                    
                    if not book:
                        return
                        
                    book_id = book.path

                    # 通过列键识别“查看详情”列（基于列键而非索引，避免权限过滤导致列索引偏移）
                    col_key_value = ""
                    try:
                        col_key_value = event.cell_key.column_key.value or ""
                    except Exception:
                        col_key_value = ""
                    if col_key_value == "details_action":
                        self.logger.info(f"点击查看详情按钮: {book_id}")
                        self._view_book_details(book_id)
                        event.stop()
                    
                    # 处理操作按钮列：统一按列键识别，避免新增列后索引偏移
                    action_keys = (
                        "read_action", "browser_read_action", "view_action",
                        "rename_action", "preview_action", "delete_action",
                        "categories_action",
                    )
                    if col_key_value in action_keys:
                        if col_key_value == "read_action":
                            self.logger.info(f"点击阅读按钮打开书籍: {book_id}")
                            if getattr(self.app, "has_permission", lambda k: True)("bookshelf.read"):
                                self._open_book_fallback(book_id)
                            else:
                                self.notify(get_global_i18n().t("bookshelf.np_read"), severity="warning")
                        elif col_key_value == "browser_read_action":
                            self.logger.info(f"点击浏览器阅读按钮打开书籍: {book_id}")
                            if getattr(self.app, "has_permission", lambda k: True)("bookshelf.read"):
                                self._open_book_in_browser(book_id)
                            else:
                                self.notify(get_global_i18n().t("bookshelf.np_read"), severity="warning")
                        elif col_key_value == "view_action":
                            self.logger.info(f"点击查看文件按钮: {book_id}")
                            if getattr(self.app, "has_permission", lambda k: True)("bookshelf.view_file"):
                                self._view_file(book_id)
                            else:
                                self.notify(get_global_i18n().t("bookshelf.np_view_file"), severity="warning")
                        elif col_key_value == "rename_action":
                            self.logger.info(f"点击重命名按钮: {book_id}")
                            if getattr(self.app, "has_permission", lambda k: True)("bookshelf.rename_book"):
                                self._rename_book(book_id)
                            else:
                                self.notify(get_global_i18n().t("bookshelf.np_rename"), severity="warning")
                        elif col_key_value == "preview_action":
                            self.logger.info(f"点击预览按钮: {book_id}")
                            self._preview_book(book_id)
                        elif col_key_value == "delete_action":
                            self.logger.info(f"点击删除按钮: {book_id}")
                            if getattr(self.app, "has_permission", lambda k: True)("bookshelf.delete_book"):
                                self._delete_book(book_id)
                            else:
                                self.notify(get_global_i18n().t("bookshelf.np_delete"), severity="warning")
                        elif col_key_value == "categories_action":
                            self.logger.info(f"点击设置分类按钮: {book_id}")
                            self._edit_book_categories(book_id)
                        event.stop()
                    
                    # 处理标题列点击：复制书名到剪贴板（按列键识别）
                    elif col_key_value == "title" or column_key == 1:
                        self._copy_book_title_to_clipboard(book.title)
                        event.stop()

                    # 处理筛选列（作者、格式、标签）
                    # 列索引从0开始：2=作者, 3=格式, 7=标签
                    elif column_key in [2, 3, 7]:
                        self._handle_column_filter(column_key, book)
                        event.stop()
                        
                else:
                    self.logger.warning(f"行索引超出范围: row_index={row_index}, 总数据长度={len(self._all_books)}, 起始索引={start_index}")
            else:
                self.logger.debug("单元格选择事件没有坐标信息")
        except Exception as e:
            self.logger.error(f"处理单元格选择时出错: {e}")
    
    def _copy_book_title_to_clipboard(self, title: str) -> None:
        """复制书名到剪贴板
        
        Args:
            title: 书籍标题
        """
        try:
            # 使用pyperclip复制到剪贴板
            import pyperclip
            pyperclip.copy(title)
            self.notify(get_global_i18n().t("bookshelf.title_copied", title=title), severity="information")
        except ImportError:
            # 如果pyperclip未安装，尝试使用系统命令
            import subprocess
            import platform
            
            system = platform.system()
            try:
                if system == 'Darwin':  # macOS
                    subprocess.run(['pbcopy'], input=title, text=True, check=True)
                elif system == 'Windows':  # Windows
                    subprocess.run(['clip'], input=title, text=True, check=True, shell=True)
                else:  # Linux
                    # 尝试使用xclip或xsel
                    try:
                        subprocess.run(['xclip', '-selection', 'clipboard'], input=title, text=True, check=True)
                    except (subprocess.SubprocessError, FileNotFoundError):
                        subprocess.run(['xsel', '--clipboard', '--input'], input=title, text=True, check=True)
                
                self.notify(get_global_i18n().t("bookshelf.title_copied", title=title), severity="information")
            except Exception as e:
                self.logger.error(f"复制书名到剪贴板失败: {e}")
                self.notify(get_global_i18n().t("cannot_copy"), severity="error")
        except Exception as e:
            self.logger.error(f"复制书名到剪贴板失败: {e}")
            self.notify(get_global_i18n().t("cannot_copy"), severity="error")

    def _edit_book_categories(self, book_path: str) -> None:
        """打开分类选择器，为单本书籍设置或修改分类。"""
        book = self.bookshelf.get_book(book_path)
        if book is None:
            self.notify(get_global_i18n().t("cannot_copy"), severity="warning")
            return

        def _on_categories(categories: Optional[List[str]]) -> None:
            if categories is None:
                return
            try:
                saved = self.bookshelf.db_manager.update_book_categories(book_path, categories)
                self.logger.info(
                    "书架单本分类保存: path=%s, before=%s, after=%s, saved=%s",
                    book_path, book.categories, categories, saved,
                )
                if saved:
                    book.categories = list(categories)
                    self._load_books()
                    self.notify(
                        get_global_i18n().t("common.categories_updated"),
                        severity="information",
                    )
                else:
                    self.notify(
                        get_global_i18n().t("common.category_update_failed"),
                        severity="error",
                    )
            except Exception as exc:
                self.logger.error(f"更新分类失败: {exc}")
                self.notify(
                    get_global_i18n().t("common.category_update_failed"),
                    severity="error",
                )

        self.app.push_screen(
            CategoryPickerDialog(
                self.theme_manager,
                book.categories,
                suggest_path=book.path,
                suggest_title=book.title,
                suggest_tags=book.tags,
            ),
            _on_categories,
        )

    def _copy_focused_book_title(self) -> None:
        """复制当前焦点所在行的书籍标题到剪贴板"""
        try:
            table = self.query_one("#books-table", DataTable)
            
            # 检查是否有有效行
            if not table.rows or table.cursor_row is None or table.cursor_row < 0:
                self.notify(get_global_i18n().t("bookshelf.no_books"), severity="warning")
                return
            
            # 计算当前光标行对应的书籍索引
            start_index = (self._current_page - 1) * self._books_per_page
            row_index = table.cursor_row
            
            # 检查是否超出范围
            if row_index >= len(self._all_books) - start_index:
                self.logger.warning(f"行索引超出范围: row_index={row_index}, 总数据长度={len(self._all_books)}, 起始索引={start_index}")
                return
            
            # 获取对应书籍
            book = self._all_books[start_index + row_index]
            if not book:
                return
            
            # 复制书籍标题（去除可能的前缀标记）
            title = book.title
            if title.startswith("[🈚] ") or title.startswith("[书籍文件不存在] "):
                # 提取原始标题
                if title.startswith("[🈚] "):
                    title = title[5:]  # 去掉 "[🈚] " 前缀
                else:
                    title = title[len("[书籍文件不存在] "):]  # 去掉前缀
            
            self._copy_book_title_to_clipboard(title)
            
        except Exception as e:
            self.logger.error(f"复制焦点书籍标题失败: {e}")
            self.notify(get_global_i18n().t("cannot_copy"), severity="error")

    def action_view_book_details(self) -> None:
        """快捷键 i：打开当前焦点书籍的详情弹窗。

        若详情弹窗已处于屏幕栈顶，由弹窗自身的 i 绑定负责关闭；本方法
        仅在书架主页面激活时执行（打开当前焦点书籍详情）。
        """
        try:
            table = self.query_one("#books-table", DataTable)
            if not table.rows or table.cursor_row is None or table.cursor_row < 0:
                self.notify(get_global_i18n().t("bookshelf.no_books"), severity="warning")
                return

            start_index = (self._current_page - 1) * self._books_per_page
            row_index = table.cursor_row
            if row_index >= len(self._all_books) - start_index:
                return

            book = self._all_books[start_index + row_index]
            if not book:
                return
            self._view_book_details(book.path)
        except Exception as e:
            self.logger.error(f"通过快捷键打开详情失败: {e}")

    def _get_book_source(self, book_path: str) -> str:
        """反查书籍来源（爬取站点名称）；非爬取书籍返回「本地导入」。"""
        try:
            source_map = self.bookshelf.db_manager.get_crawl_history_source_map([book_path])
            info = source_map.get(os.path.abspath(book_path))
            if info and info.get("site_id"):
                site = self.bookshelf.db_manager.get_novel_site_by_id(info["site_id"])
                if site and site.get("name"):
                    return site["name"]
        except Exception:
            pass
        return get_global_i18n().t("book_details.local_import")

    def _build_book_view_data(self, book_path: str):
        """组装书库书籍的统一视图数据（详情 / 预览 / 查看文件 / 浏览器阅读共用）。"""
        from src.ui.utils.book_view_utils import build_view_data

        data = build_view_data(
            book_path,
            bookshelf=self.bookshelf,
            source_getter=self._get_book_source,
        )

        def browser_read() -> None:
            # 与书库表格的「浏览器阅读」按钮走同一入口（含权限与进度同步）
            if getattr(self.app, "has_permission", lambda k: True)("bookshelf.read"):
                self._open_book_in_browser(book_path)
            else:
                self.notify(get_global_i18n().t("bookshelf.np_read"), severity="warning")

        data.browser_read_callback = browser_read
        return data

    def _view_book_details(self, book_path: str) -> None:
        """打开统一书籍视图的详情（弹窗内可直接预览 / 查看文件）。"""
        try:
            dialog = self._build_book_details_dialog(book_path)
            if dialog is not None:
                self.app.push_screen(dialog)
        except Exception as e:
            self.logger.error(f"打开书籍详情失败: {e}")
            self.notify(get_global_i18n().t("common.action_failed"), severity="error")

    def _build_book_details_dialog(self, book_path: str):
        """构建书籍详情视图（保留方法名以兼容既有调用）。"""
        from src.ui.utils.book_view_utils import make_book_view_dialog

        if self.bookshelf.get_book(book_path) is None:
            self.notify(get_global_i18n().t("common.book_not_found"), severity="warning")
            return None
        return make_book_view_dialog(
            self._build_book_view_data(book_path), self.theme_manager, "details"
        )

    def _handle_column_filter(self, column_key: int, book) -> None:
        """处理列筛选功能
        
        Args:
            column_key: 列索引
            book: 书籍对象
        """
        try:
            # 根据列索引处理不同的筛选逻辑
            if column_key == 2:  # 作者列
                filter_value = book.author
                filter_type = "author"
                filter_display = f"作者: {filter_value}"
            elif column_key == 3:  # 格式列
                filter_value = book.format.lower().lstrip('.')
                filter_type = "format"
                filter_display = f"格式: {filter_value.upper()}"
            elif column_key == 7:  # 标签列
                filter_value = book.tags if book.tags else ""
                filter_type = "tags"
                filter_display = f"标签: {filter_value}"
            else:
                return
            
            # 如果筛选值为空，则不执行筛选
            if not filter_value:
                self.notify(f"{filter_display} 为空，无法筛选", severity="warning")
                return
            
            # 执行筛选操作
            self._perform_column_filter(filter_type, filter_value, filter_display)
            
        except Exception as e:
            self.logger.error(f"处理列筛选时出错: {e}")
            self.notify(f"筛选操作失败: {e}", severity="error")
    
    def _perform_column_filter(self, filter_type: str, filter_value: str, filter_display: str) -> None:
        """执行列筛选操作
        
        Args:
            filter_type: 筛选类型（author/format/tags）
            filter_value: 筛选值
            filter_display: 筛选显示文本
        """
        try:
            # 重置到第一页
            self._current_page = 1
            
            # 根据筛选类型设置不同的搜索条件
            if filter_type == "author":
                # 作者筛选
                self._search_keyword = ""
                self._search_format = "all"
                self._search_author = filter_value
                
                # 更新作者筛选下拉框
                author_filter = self.query_one("#bookshelf-source-filter", Select)
                author_filter.value = filter_value
                
            elif filter_type == "format":
                # 格式筛选
                self._search_keyword = ""
                self._search_format = filter_value
                self._search_author = "all"
                
                # 更新格式筛选下拉框
                format_filter = self.query_one("#bookshelf-format-filter", Select)
                format_filter.value = filter_value
                
            elif filter_type == "tags":
                # 标签筛选 - 使用关键词搜索
                self._search_keyword = filter_value
                self._search_format = "all"
                self._search_author = "all"
                
                # 更新搜索输入框
                search_input = self.query_one("#bookshelf-search-input", Input)
                search_input.value = filter_value
                
                # 重置下拉框
                format_filter = self.query_one("#bookshelf-format-filter", Select)
                format_filter.value = "all"
                author_filter = self.query_one("#bookshelf-source-filter", Select)
                author_filter.value = "all"
            
            # 重新加载书籍数据
            self._load_books(self._search_keyword, self._search_format, self._search_author)
            
            # 显示筛选结果通知
            total_books = len(self._all_books)
            self.notify(
                f"已按 {filter_display} 筛选，共找到 {total_books} 本书", 
                severity="information"
            )
            
        except Exception as e:
            self.logger.error(f"执行列筛选操作时出错: {e}")
            self.notify(f"筛选操作失败: {e}", severity="error")
    
    def _open_book_fallback(self, book_path: str) -> None:
        """备用方法打开书籍"""
        try:
            # 从书架中获取书籍对象
            book = self.bookshelf.get_book(book_path)
            if book:
                # 创建阅读器屏幕并推入
                from src.ui.screens.reader_screen import ReaderScreen
                from src.core.bookmark import BookmarkManager
                
                bookmark_manager = BookmarkManager()
                reader_screen = ReaderScreen(
                    book=book,
                    theme_manager=self.theme_manager,
                    statistics_manager=self.statistics_manager,
                    bookmark_manager=bookmark_manager,
                    bookshelf=self.bookshelf
                )
                self.app.push_screen(reader_screen)
            else:
                self.logger.error(f"未找到书籍: {book_path}")
                self.notify(f"{get_global_i18n().t("common.book_not_found")}: {book_path}", severity="error")
        except Exception as e:
            self.logger.error(f"打开书籍失败: {e}")
            self.notify(f"{get_global_i18n().t("common.open_book_failed")}: {e}", severity="error")
    
    def _view_file(self, book_path: str) -> None:
        """查看书籍文件（统一走 book_view_utils 的文件定位逻辑）。"""
        from src.ui.utils.book_view_utils import reveal_book_file
        reveal_book_file(self, book_path)
    
    def _open_book_in_browser(self, book_path: str) -> None:
        """使用浏览器打开书籍（离线版：生成本地 HTML 文件）。"""
        try:
            from src.utils.browser_reader import BrowserReader
            
            # 检查文件是否存在
            if not os.path.exists(book_path):
                self.notify(f"{get_global_i18n().t("common.file_not_exist")}: {book_path}", severity="error")
                return
            
            # 获取书籍
            book = self.bookshelf.get_book(book_path)
            if not book:
                self.notify(get_global_i18n().t("common.book_not_found"), severity="error")
                return
            
            # 保存书籍路径，避免回调函数中的作用域问题
            book_path_for_callback = book.path
            
            # 保存进度回调
            def on_progress_save(progress: float, scroll_top: int, scroll_height: int,
                             current_page: Optional[int] = None, total_pages: Optional[int] = None,
                             word_count: Optional[int] = None) -> None:
                """保存阅读进度"""
                self.logger.info(f"收到保存进度回调: progress={progress:.4f} (小数), scrollTop={scroll_top}px, scrollHeight={scroll_height}px")
                if current_page is not None:
                    self.logger.info(f"current_page={current_page}, total_pages={total_pages}")
                if word_count is not None:
                    self.logger.info(f"word_count={word_count}")

                try:
                    # 保存阅读进度到数据库
                    from src.core.bookmark import BookmarkManager
                    bookmark_manager = BookmarkManager()

                    # 如果前端没有传递页数信息，根据进度估算
                    if total_pages is None or total_pages <= 0:
                        total_pages = int(scroll_height / 1000)  # 假设每页1000px
                    if current_page is None:
                        current_page = int(progress * total_pages)

                    self.logger.info(f"准备保存到数据库: book_path={book_path_for_callback}, current_page={current_page}, total_pages={total_pages}")

                    # 保存阅读信息
                    # 注意：必须传入当前用户ID，否则多用户模式下会被存到 user_id=0，
                    # 而书架按 self.current_user_id 读取，导致“同步成功但刷新后进度不变”
                    success = bookmark_manager.save_reading_info(
                        book_path_for_callback,
                        current_page=current_page,
                        total_pages=total_pages,
                        reading_progress=progress,
                        scroll_top=scroll_top,
                        scroll_height=scroll_height,
                        word_count=word_count if word_count is not None else None,
                        user_id=self.bookshelf.current_user_id
                    )

                    if success:
                        self.logger.info(f"保存浏览器阅读进度成功: {progress:.4f} ({progress*100:.2f}%), 位置: {scroll_top}px")
                        # 同步更新书架内存缓存，否则要重启才能在书库页面看到最新进度
                        try:
                            from datetime import datetime
                            cache = self.bookshelf._reading_info_cache.setdefault(book_path_for_callback, {})
                            cache['reading_progress'] = progress
                            cache['last_read_date'] = datetime.now().isoformat()
                            cache['scroll_top'] = scroll_top
                            cache['scroll_height'] = scroll_height
                            cache['current_page'] = current_page
                            cache['total_pages'] = total_pages
                            cache['word_count'] = word_count if word_count is not None else cache.get('word_count', 0)
                            # 书库页面若仍处于挂载状态（例如在后台），立即刷新当前页显示
                            if self.is_attached:
                                self.app.call_from_thread(
                                    lambda: self._load_current_page(page_change_only=True)
                                )
                        except Exception as e:
                            self.logger.warning(f"更新书架进度缓存失败（不影响已保存的数据库记录）: {e}")
                    else:
                        self.logger.error(f"保存浏览器阅读进度失败: save_reading_info 返回 False")
                except Exception as e:
                    self.logger.error(f"保存阅读进度异常: {e}", exc_info=True)
            
            # 加载进度回调
            def on_progress_load(book_id: str = "") -> Optional[Dict[str, Any]]:
                """加载阅读进度"""
                try:
                    from src.core.bookmark import BookmarkManager
                    bookmark_manager = BookmarkManager()

                    reading_info = bookmark_manager.get_reading_info(
                        book_path_for_callback, user_id=self.bookshelf.current_user_id)
                    self.logger.debug(f"从数据库获取到阅读信息: {reading_info}")

                    if reading_info:
                        progress = reading_info.get('progress', 0)
                        scroll_top = reading_info.get('scrollTop', 0)
                        scroll_height = reading_info.get('scrollHeight', 0)

                        # 只要有 progress 数据就返回，即使 scroll_top 为 0 也返回
                        if progress > 0:
                            self.logger.debug(f"返回阅读进度: {progress:.2f}%, 位置: {scroll_top}px, 高度: {scroll_height}px")
                            return {
                                'progress': progress,
                                'scrollTop': scroll_top,
                                'scrollHeight': scroll_height if scroll_height > 0 else 10000
                            }
                        else:
                            self.logger.debug("阅读进度为 0，不返回进度数据")
                    else:
                        self.logger.debug("数据库中没有阅读进度数据")
                except Exception as e:
                    self.logger.error(f"加载阅读进度失败: {e}")

                return None
            
            # 使用自定义浏览器阅读器打开，支持进度同步
            success, message = BrowserReader.open_book_in_browser(
                book_path,
                theme=self.theme_manager.get_current_theme_name(),
                on_progress_save=on_progress_save,
                on_progress_load=on_progress_load
            )
            
            if success:
                self.notify(message, severity="information")
            else:
                self.notify(message, severity="error")
            
        except Exception as e:
            self.logger.error(f"浏览器打开书籍失败: {e}")
            self.notify(f"浏览器打开书籍失败: {e}", severity="error")
    
    def _rename_book(self, book_path: str) -> None:
        """重命名书籍"""
        try:
            # 获取书籍信息
            book = self.bookshelf.get_book(book_path)
            if not book:
                self.notify(get_global_i18n().t("common.book_not_found"), severity="error")
                return
            
            # 显示重命名对话框
            from src.ui.dialogs.rename_book_dialog import RenameBookDialog
            
            def handle_rename_result(result: Optional[Dict[str, Any]]) -> None:
                """处理重命名结果"""
                if result and result.get("success"):
                    new_title = result.get("new_title", "")
                    book_path = result.get("book_path", "")
                    
                    if not new_title or not book_path:
                        self.notify(get_global_i18n().t("bookshelf.rename_failed"), severity="error")
                        return
                    
                    # 执行重命名操作
                    if self.bookshelf.rename_book(book_path, new_title):
                        self.notify(
                            get_global_i18n().t("bookshelf.rename_success", title=new_title),
                            severity="information"
                        )
                        # 刷新书架显示
                        self._refresh_bookshelf()
                    else:
                        self.notify(get_global_i18n().t("bookshelf.rename_failed"), severity="error")
            
            # 弹出重命名对话框
            self.app.push_screen(
                RenameBookDialog(book.title, book_path),
                callback=handle_rename_result
            )
            
        except Exception as e:
            self.logger.error(f"重命名书籍失败: {e}")
            self.notify(f"{get_global_i18n().t('bookshelf.rename_failed')}: {e}", severity="error")

    def _delete_book(self, book_path: str) -> None:
        """删除书籍"""
        try:
            # 显示确认对话框
            from src.ui.dialogs.confirm_dialog import ConfirmDialog
            
            def handle_delete_result(result: Optional[bool]) -> None:
                """处理删除确认结果"""
                if result:
                    # 确认删除
                    try:
                        # 从书架中删除书籍（同时删除物理文件）
                        success = self.bookshelf.remove_book(book_path, delete_file=True)
                        if success:
                            self.notify(
                                get_global_i18n().t("bookshelf.delete_book_success") +
                                " · " + get_global_i18n().t("recycle_bin.deleted_tip"),
                                severity="information",
                            )
                            # 清空缓存以强制重新加载
                            self.clear_cache()
                            # 设置一个特殊的搜索参数，强制_load_books认为搜索条件已改变
                            self._last_search_params = "__force_reload__"
                            # 刷新书库内存缓存和书架列表（保持当前搜索条件）
                            self.bookshelf._load_books()
                            self._load_books(
                                search_keyword=self._search_keyword,
                                search_format=self._search_format,
                                search_author=self._search_author,
                                from_search=self._search_keyword != "" or self._search_format != "all" or self._search_author != "all"
                            )
                            # 发送书架刷新消息，通知 FileExplorerScreen 更新
                            try:
                                self.app.post_message(RefreshBookshelfMessage())
                                logger.info("已发送书架刷新消息（删除了 1 本书籍）")
                            except Exception as e:
                                logger.error(f"发送书架刷新消息失败: {e}")
                        else:
                            self.notify(get_global_i18n().t("bookshelf.delete_book_failed"), severity="error")
                    except Exception as e:
                        self.logger.error(f"删除书籍时发生错误: {e}")
                        self.notify(f"{get_global_i18n().t("bookshelf.delete_book_failed")}: {e}", severity="error")
            
            # 显示确认对话框
            book = self.bookshelf.get_book(book_path)
            if book:
                confirm_dialog = ConfirmDialog(
                    self.theme_manager,
                    get_global_i18n().t("common.confirm_delete"),
                    get_global_i18n().t("bookshelf.confirm_delete_message", book=book.title)
                )
                self.app.push_screen(confirm_dialog, handle_delete_result)  # type: ignore
            else:
                self.notify(get_global_i18n().t("bookshelf.did_not_find_book"), severity="error")
                
        except Exception as e:
            self.logger.error(f"删除书籍失败: {e}")
            self.notify(f"{get_global_i18n().t("bookshelf.delete_book_failed")}: {e}", severity="error")
    
    def on_data_table_row_selected(self, event) -> None:
        """
        数据表行选择时的回调
        
        Args:
            event: 行选择事件
        """
        row_key = event.row_key.value
        self.logger.info(f"选择书籍行键: {row_key}")
        
        # 通过行键映射获取实际书籍路径
        book_id = self._row_key_mapping.get(row_key)
        if not book_id:
            self.logger.error(f"未找到行键对应的书籍路径: {row_key}")
            return
            
        self.logger.info(f"选择书籍: {book_id}")
        # 类型安全的open_book调用
        app_instance = self.app
        if hasattr(app_instance, 'open_book'):
            app_instance.open_book(book_id)  # type: ignore[attr-defined]
        
    def on_key(self, event: events.Key) -> None:
        """
        键盘事件处理（仅处理需要与DataTable交互的特殊按键）

        Args:
            event: 键盘事件
        """
        # 只在当前屏幕是活动屏幕时才处理快捷键,避免 ModalScreen 打开时的事件穿透
        if self.app.screen is not self:
            return

        table = self.query_one("#books-table", DataTable)
        
        if event.key == "escape" or event.key == "q":
            # ESC键或Q键返回（仅一次 pop，并停止冒泡）
            self.app.pop_screen()
            event.stop()

        # 上下方向键的边界自动翻页已由 PagingDataTable 统一处理
        elif event.key == "n":
            # N键下一页
            self._go_to_next_page()
            event.prevent_default()
        elif event.key == "p":
            # P键上一页
            self._go_to_prev_page()
            event.prevent_default()
        elif event.key in ["1", "2", "3", "4", "5", "6", "7", "8", "9", "0"]:
            # 数字键1-9：打开对应序号的书籍, 0: 打开第10个书籍
            book_key = "10" if event.key == "0" else event.key
            if book_key in self._book_index_mapping:
                book_path = self._book_index_mapping[book_key]
                display_key = "0" if book_key == "10" else book_key
                self.logger.info(f"按数字键 {display_key} 打开书籍: {book_path}")
                # 使用备用方法打开书籍
                if getattr(self.app, "has_permission", lambda k: True)("bookshelf.read"):
                    self._open_book_fallback(book_path)
                else:
                    self.notify(get_global_i18n().t("bookshelf.np_read"), severity="warning")
                event.prevent_default()
            else:
                # 如果该序号没有对应的书籍，显示提示
                display_key = "0" if book_key == "10" else book_key
                self.notify(
                    get_global_i18n().t("bookshelf.no_book_position", book_index=display_key),
                    severity="warning"
                )
                event.prevent_default()
        
        
    def _show_search_dialog(self) -> None:
        """显示搜索对话框"""
        def handle_search_result(result: Any) -> None:
            """处理搜索结果"""
            if result:
                # 搜索对话框返回的是SearchResult对象，直接打开对应的书籍
                from src.core.search import SearchResult
                if isinstance(result, SearchResult):
                    app_instance = self.app
                    if hasattr(app_instance, 'open_book'):
                        app_instance.open_book(result.book_id)  # type: ignore[attr-defined]
        
        # 使用现有的搜索对话框，传入已经设置了用户权限的书架实例
        from src.ui.dialogs.search_dialog import SearchDialog
        dialog = SearchDialog(self.theme_manager, bookshelf=self.bookshelf)
        self.app.push_screen(dialog, handle_search_result)
        
    def _show_sort_menu(self) -> None:
        """显示排序菜单"""
        def handle_sort_result(result: Optional[Dict[str, Any]]) -> None:
            """处理排序结果"""
            if result:
                # 保存排序配置
                self._sort_column = result["sort_key"]
                self._sort_reverse = result["reverse"]

                # 对当前书籍列表进行排序（保持搜索条件）
                # 核心概念：阅读进度 100% 的永远在最后面，无论什么排序方式
                not_completed_books = []
                completed_books = []

                for book in self._all_books:
                    reading_info = self.bookshelf._reading_info_cache.get(book.path, {})
                    progress = reading_info.get('reading_progress', 0)
                    if progress >= 1.0:
                        completed_books.append(book)
                    else:
                        not_completed_books.append(book)

                self.logger.debug(f"排序前 - 未完成: {len(not_completed_books)}, 已完成: {len(completed_books)}")

                # 预先获取阅读信息
                reading_info_cache = {}
                for book in not_completed_books + completed_books:
                    reading_info = self.bookshelf.get_book_reading_info(book.path)
                    reading_info_cache[book.path] = reading_info

                def get_sort_key(book):
                    return self._get_sort_key_with_cache(book, self._sort_column, reading_info_cache)

                not_completed_books.sort(key=get_sort_key, reverse=self._sort_reverse)
                completed_books.sort(key=get_sort_key, reverse=self._sort_reverse)

                # 合并：未完成在前，已完成在后
                sorted_books = not_completed_books + completed_books

                self.logger.debug(f"排序后 - 总计: {len(sorted_books)}, 排序字段: {self._sort_column}, 倒序: {self._sort_reverse}")
                if not_completed_books:
                    self.logger.debug(f"未完成前3本: {[b.title[:15] for b in not_completed_books[:3]]}")
                if completed_books:
                    self.logger.debug(f"已完成前3本: {[b.title[:15] for b in completed_books[:3]]}")

                # 更新当前书籍列表
                self._all_books = sorted_books

                # 更新表格显示排序后的书籍
                table = self.query_one("#books-table", DataTable)
                table.clear()
                table._cell_tooltips = {}

                # 更新序号到书籍路径的映射
                self._book_index_mapping = {}
                # 创建行键到书籍路径的映射
                self._row_key_mapping = {}

                for index, book in enumerate(sorted_books, 1):
                    # 存储序号到路径的映射
                    self._book_index_mapping[str(index)] = book.path
                    # 存储行键到路径的映射
                    row_key = f"{book.path}_{index}"
                    self._row_key_mapping[row_key] = book.path

                    # 从reading_history表获取阅读信息
                    reading_info = self.bookshelf.get_book_reading_info(book.path)
                    last_read = reading_info.get('last_read_date') or ""
                    # 数据库中存储的是小数(0-1),需要乘以100转换为百分比显示
                    progress = reading_info.get('reading_progress', 0) * 100

                    # 格式化标签显示（直接显示逗号分隔的字符串）
                    tags_display = book.tags if book.tags else ""

                    # 分类：竖线分隔，超长截断；完整内容放入单元格 tooltip
                    categories_full = " | ".join(
                        c.strip() for c in (getattr(book, "categories", []) or []) if str(c).strip()
                    )
                    if categories_full:
                        table._cell_tooltips[(row_key, "categories")] = categories_full
                    categories_display = self._format_categories(categories_full)

                    # 添加操作按钮
                    # 文件不存在时，不显示阅读、浏览器阅读、查看文件、重命名、预览按钮
                    if getattr(book, 'file_not_found', False):
                        read_button = ""
                        browser_read_button = ""
                        view_file_button = ""
                        rename_button = ""
                        preview_button = ""
                        delete_button = f"[{get_global_i18n().t('common.delete')}]"
                    else:
                        read_button = f"[{get_global_i18n().t('common.read')}]"
                        browser_read_button = f"[{get_global_i18n().t('common.browser')}]"
                        view_file_button = f"[{get_global_i18n().t('common.view_file')}]"
                        rename_button = f"[{get_global_i18n().t('common.rename')}]"
                        preview_button = f"[{get_global_i18n().t('common.preview')}]"
                        delete_button = f"[{get_global_i18n().t('common.delete')}]"
                    # 查看详情按钮（只读，始终显示）
                    details_button = f"[{get_global_i18n().t('book_details.view_details')}]"

                    # 如果文件不存在，在标题前添加标记
                    display_title = book.title
                    if getattr(book, 'file_not_found', False):
                        display_title = f"[书籍文件不存在] {book.title}"

                    # 格式化文件大小显示
                    from src.utils.file_utils import FileUtils
                    size_display = FileUtils.format_file_size(book.file_size) if hasattr(book, 'file_size') and book.file_size else ""

                    # 以「列键 -> 值」字典构建整行数据，再按表格实际存在的列顺序取值，
                    # 保证行值与列一一对应（兼容按权限过滤操作列）。
                    row_data = {
                        "id": str(index),
                        "title": display_title,
                        "author": book.author,
                        "format": book.format.upper(),
                        "size": size_display,
                        "last_read": last_read,
                        "progress": f"{progress:.1f}%",
                        "tags": tags_display,
                        "categories": categories_display,
                        "categories_action": f"[{get_global_i18n().t('common.set_categories')}]",
                        "read_action": read_button,
                        "browser_read_action": browser_read_button,
                        "view_action": view_file_button,
                        "rename_action": rename_button,
                        "preview_action": preview_button,
                        "delete_action": delete_button,
                        "details_action": details_button,
                    }
                    table.add_row(
                        *[row_data[k] for k in self._visible_column_keys(table)],
                        key=f"{book.path}_{index}"  # 使用唯一的key，避免重复（book.path + 索引）
                    )
                self._total_pages = max(1, (len(self._all_books) + self._books_per_page - 1) // self._books_per_page)
                # 回到第一页
                self._current_page = 1

                # 更新分页控件状态
                self._update_pagination_controls()

                # 将字段名映射到翻译文本
                sort_key_translations = {
                    "title": get_global_i18n().t("common.book_name"),
                    "author": get_global_i18n().t("common.author"),
                    "add_date": get_global_i18n().t("bookshelf.add_date"),
                    "last_read_date": get_global_i18n().t("bookshelf.last_read"),
                    "progress": get_global_i18n().t("common.progress"),
                    "file_size": get_global_i18n().t("bookshelf.file_size")
                }

                # 将排序顺序映射到翻译文本
                order_translations = {
                    False: get_global_i18n().t("sort.ascending"),
                    True: get_global_i18n().t("sort.descending")
                }

                translated_sort_key = sort_key_translations.get(
                    result["sort_key"], result["sort_key"]
                )
                translated_order = order_translations.get(
                    result["reverse"], result["reverse"]
                )

                self.notify(
                    get_global_i18n().t("sort.applied", sort_key=translated_sort_key, order=translated_order),
                    severity="information"
                )
        
        # 显示排序对话框
        dialog = SortDialog(self.theme_manager)
        self.app.push_screen(dialog, handle_sort_result)
        
    def _apply_permissions(self) -> None:
        """按权限禁用/隐藏按钮（无权限时隐藏按钮）"""
        try:
            # 工具栏按钮 - 根据权限显示或隐藏
            search_btn = self.query_one("#search-btn", Button)
            search_btn.display = getattr(self.app, "has_permission", lambda k: True)("bookshelf.read")
            
            sort_btn = self.query_one("#sort-btn", Button)
            sort_btn.display = getattr(self.app, "has_permission", lambda k: True)("bookshelf.read")
            
            batch_ops_btn = self.query_one("#batch-ops-btn", Button)
            batch_ops_btn.display = getattr(self.app, "has_permission", lambda k: True)("bookshelf.delete_book")
            
            refresh_btn = self.query_one("#refresh-btn", Button)
            refresh_btn.display = getattr(self.app, "has_permission", lambda k: True)("bookshelf.read")
        except Exception:
            pass
        try:
            # 底部按钮 - 根据权限显示或隐藏
            add_book_btn = self.query_one("#add-book-btn", Button)
            add_book_btn.display = getattr(self.app, "has_permission", lambda k: True)("bookshelf.add_book")
            
            scan_directory_btn = self.query_one("#scan-directory-btn", Button)
            scan_directory_btn.display = getattr(self.app, "has_permission", lambda k: True)("bookshelf.scan_directory")
            
            get_books_btn = self.query_one("#get-books-btn", Button)
            get_books_btn.display = getattr(self.app, "has_permission", lambda k: True)("bookshelf.get_books")
        except Exception:
            pass
    
    
    def _show_batch_ops_menu(self) -> None:
        """显示批量操作菜单"""
        def handle_batch_ops(result: Optional[Dict[str, Any]]) -> None:
            """处理批量操作结果"""
            if result and result.get("refresh"):
                # 批量操作弹窗内可能直接改动了数据库，先同步底层书库缓存，
                # 再刷新页面（弹窗只在用户主动关闭时返回一次刷新标志）
                try:
                    self.bookshelf._load_books()
                except Exception as e:
                    logger.debug(f"刷新书库缓存失败: {e}")
                # 重新加载书籍数据（保持当前搜索条件）
                self._load_books(
                    search_keyword=self._search_keyword,
                    search_format=self._search_format,
                    search_author=self._search_author,
                    from_search=self._search_keyword != "" or self._search_format != "all" or self._search_author != "all"
                )
                self.notify(
                    get_global_i18n().t("common.batch_ops_done"),
                    severity="information"
                )
        
        # 显示批量操作对话框
        dialog = BatchOpsDialog(self.theme_manager, self.bookshelf)
        self.app.push_screen(dialog, handle_batch_ops)
        
    def _show_add_book_dialog(self) -> None:
        """显示添加书籍对话框 - 使用文件资源管理器屏幕（选择后后台异步导入，无需等待）"""
        def handle_add_book_result(result: Optional[str | List[str]]) -> None:
            """处理添加书籍结果（后台异步导入，不阻塞 UI）"""
            if not result:
                return
            file_paths = result if isinstance(result, list) else [result]
            self._import_books_async(file_paths)
        
        # 使用文件资源管理器屏幕，启用多选模式
        from src.ui.screens.file_explorer_screen import FileExplorerScreen
        
        file_explorer_screen = FileExplorerScreen(
            theme_manager=self.theme_manager,
            bookshelf=self.bookshelf,
            statistics_manager=self.statistics_manager,
            selection_mode="file",
            title=get_global_i18n().t("common.add_book"),
            multiple=True,  # 启用多选模式
            initial_path=self.bookshelf.data_dir,  # 默认打开设置中的书库文件夹
            recursive_diff=True  # 差异模式下递归扫描子目录，自动识别子目录中未添加的书籍
        )
        
        self.app.push_screen(file_explorer_screen, handle_add_book_result)
        
    def _show_scan_directory_dialog(self) -> None:
        """显示扫描目录对话框 - 使用文件资源管理器屏幕（选择后后台异步导入，无需等待）"""
        def handle_directory_result(result: Optional[str]) -> None:
            """处理目录选择结果（后台异步导入，不阻塞 UI）"""
            if result:
                self._import_directory_async(result)
        
        # 使用文件资源管理器屏幕
        from src.ui.screens.file_explorer_screen import FileExplorerScreen
        
        file_explorer_screen = FileExplorerScreen(
            theme_manager=self.theme_manager,
            bookshelf=self.bookshelf,
            statistics_manager=self.statistics_manager,
            selection_mode="directory",
            title=get_global_i18n().t("common.scan_dir"),
            initial_path=self.bookshelf.data_dir  # 默认打开设置中的书库文件夹
        )
        
        self.app.push_screen(file_explorer_screen, handle_directory_result)
    
    # ------------------------------------------------------------------
    # 后台异步导入（非阻塞，用加载动画 + 通知反馈，避免目录大时长时间等待）
    # ------------------------------------------------------------------
    def _import_directory_async(self, directory: str) -> None:
        """异步扫描目录并导入书籍

        流程：先快速列举支持的书籍文件并立即通知用户 -> 后台线程逐本与书库
        对比去重并导入 -> 用非阻塞加载动画与通知实时反馈进度 -> 完成后刷新书架。
        用户选完目录即可返回书架继续操作，无需等待导入完成。
        """
        i18n = get_global_i18n()
        self._show_loading_animation(i18n.t("bookshelf.scanning_directory"))

        import threading
        from src.utils.file_utils import FileUtils

        def worker() -> None:
            # 1) 快速列举支持的书籍文件（仅扫描，不解析内容）
            book_files: List[str] = []
            try:
                for root, _, files in os.walk(directory):
                    for f in files:
                        fp = os.path.join(root, f)
                        if FileUtils.get_file_extension(fp) in SUPPORTED_FORMATS:
                            book_files.append(fp)
            except Exception as e:
                logger.error(f"扫描目录出错 {directory}: {e}")
                self.app.call_from_thread(self._hide_loading_animation)
                self.app.call_from_thread(
                    lambda: self.notify(i18n.t("bookshelf.scan_error", error=str(e)), severity="error")
                )
                return

            total = len(book_files)
            if total == 0:
                self.app.call_from_thread(self._hide_loading_animation)
                self.app.call_from_thread(
                    lambda: self.notify(i18n.t("bookshelf.no_books_found"), severity="warning")
                )
                return

            # 2) 立即通知发现数量，开始后台对比导入
            self.app.call_from_thread(
                lambda: self.notify(i18n.t("bookshelf.scan_found", count=total), severity="information")
            )

            # 3) 后台逐本导入（add_book 内部会与数据库对比去重并入库）
            added = 0
            failed: List[str] = []
            last_notify = [0]
            last_anim_pct = [-1]
            for i, fp in enumerate(book_files):
                try:
                    if self.book_manager.add_book(fp, index_content=False):
                        added += 1
                    else:
                        failed.append(fp)
                except Exception as e:
                    logger.error(f"导入书籍出错 {fp}: {e}")
                    failed.append(fp)
                pct = int((i + 1) / total * 100)
                # 仅在百分比变化时更新加载动画，避免超大目录下主线程事件队列过载
                if pct != last_anim_pct[0]:
                    last_anim_pct[0] = pct
                    msg = i18n.t("bookshelf.importing_books", current=i + 1, total=total)
                    self.app.call_from_thread(lambda m=msg, p=pct: self._show_loading_animation(m, p))
                if pct - last_notify[0] >= 10:
                    last_notify[0] = pct
                    msg = i18n.t("bookshelf.importing_books", current=i + 1, total=total)
                    self.app.call_from_thread(lambda m=msg: self.notify(m, severity="information"))

            self.app.call_from_thread(self._hide_loading_animation)
            if added > 0 or not failed:
                self.app.call_from_thread(
                    lambda: self.notify(
                        i18n.t("bookshelf.import_done", added=added, failed=len(failed)),
                        severity="information",
                    )
                )
            else:
                self.app.call_from_thread(
                    lambda: self.notify(i18n.t("bookshelf.add_books_failed"), severity="error")
                )
            self.app.call_from_thread(self._refresh_after_import)

        threading.Thread(target=worker, daemon=True).start()

    def _import_books_async(self, file_paths: List[str]) -> None:
        """后台异步导入指定书籍文件（与书库对比去重），非阻塞反馈进度"""
        if not file_paths:
            return
        i18n = get_global_i18n()
        total = len(file_paths)
        self._show_loading_animation(i18n.t("bookshelf.importing_books", current=0, total=total))

        import threading

        def worker() -> None:
            added = 0
            failed: List[str] = []
            last_notify = [0]
            last_anim_pct = [-1]
            for i, fp in enumerate(file_paths):
                try:
                    if self.book_manager.add_book(fp, index_content=False):
                        added += 1
                    else:
                        failed.append(fp)
                except Exception as e:
                    logger.error(f"导入书籍出错 {fp}: {e}")
                    failed.append(fp)
                pct = int((i + 1) / total * 100)
                if pct != last_anim_pct[0]:
                    last_anim_pct[0] = pct
                    msg = i18n.t("bookshelf.importing_books", current=i + 1, total=total)
                    self.app.call_from_thread(lambda m=msg, p=pct: self._show_loading_animation(m, p))
                if pct - last_notify[0] >= 10:
                    last_notify[0] = pct
                    msg = i18n.t("bookshelf.importing_books", current=i + 1, total=total)
                    self.app.call_from_thread(lambda m=msg: self.notify(m, severity="information"))

            self.app.call_from_thread(self._hide_loading_animation)
            if added > 0 or not failed:
                self.app.call_from_thread(
                    lambda: self.notify(
                        i18n.t("bookshelf.import_done", added=added, failed=len(failed)),
                        severity="information",
                    )
                )
            else:
                self.app.call_from_thread(
                    lambda: self.notify(i18n.t("bookshelf.add_books_failed"), severity="error")
                )
            self.app.call_from_thread(self._refresh_after_import)

        threading.Thread(target=worker, daemon=True).start()

    def _refresh_after_import(self) -> None:
        """导入完成后刷新书架（仅在当前界面仍挂载时执行，避免导航离开后报错）"""
        if not self.is_attached:
            return
        self._invalidate_books_cache()
        self._load_books(
            search_keyword=self._search_keyword,
            search_format=self._search_format,
            search_author=self._search_author,
            from_search=self._search_keyword != "" or self._search_format != "all" or self._search_author != "all"
        )
        try:
            self.app.post_message(RefreshBookshelfMessage())
            logger.info("已发送书架刷新消息（后台导入完成）")
        except Exception as e:
            logger.error(f"发送书架刷新消息失败: {e}")
        # 导入完成后，后台为新增（及此前未索引的）书籍补建全文搜索索引
        self._ensure_search_index()

    def _ensure_search_index(self) -> None:
        """后台为尚未建立全文搜索索引的书籍补建索引（非阻塞，带启动提示、加载动画与完成通知）"""
        i18n = get_global_i18n()
        # 先统计未索引书籍数量
        try:
            unindexed = self.book_manager.get_unindexed_count()
        except Exception:
            unindexed = 0
        if unindexed <= 0:
            return
        # 启动轻量提示：告知用户有多少新书需要建立搜索索引
        self.notify(
            i18n.t("bookshelf.index_start_hint", count=unindexed),
            severity="information",
        )

        def start_cb() -> None:
            self.app.call_from_thread(
                lambda: self._show_loading_animation(i18n.t("bookshelf.indexing_books"))
            )

        def progress_cb(current: int, total: int) -> None:
            pct = int(current / total * 100) if total else 100
            self.app.call_from_thread(
                lambda: self._show_loading_animation(
                    i18n.t("bookshelf.indexing_books_progress", current=current, total=total), pct
                )
            )

        def done_cb() -> None:
            self.app.call_from_thread(self._hide_loading_animation)
            self.app.call_from_thread(
                lambda: self.notify(i18n.t("bookshelf.index_done"), severity="information")
            )

        self.book_manager.index_unindexed_books(
            start_callback=start_cb, progress_callback=progress_cb, done_callback=done_cb
        )

    def _show_loading_animation(self, message: Optional[str] = None, progress: Optional[float] = None) -> None:
        """显示加载动画
        
        Args:
            message: 加载消息
            progress: 加载进度 (0-100)
        """
        if message is None:
            message = get_global_i18n().t("common.on_action")
        
        try:
            # 显示详细的加载状态
            progress_text = f"{progress:.1f}%" if progress is not None else "0%"
            logger.info(f"🔄 开始加载: {message} - 进度: {progress_text}")
            
            # 原生 LoadingIndicator：可见即动画
            try:
                if not hasattr(self, "loading_indicator"):
                    self.loading_indicator = self.query_one("#bookshelf-loading-indicator", LoadingIndicator)
            except Exception:
                pass
            try:
                if hasattr(self, "loading_indicator") and self.loading_indicator:
                    self.loading_indicator.display = True
            except Exception:
                pass

            # 更新状态栏显示加载状态和进度
            try:
                stats_label = self.query_one("#books-stats-label", Label)
                progress_text = f" ({progress:.1f}%)" if progress is not None else ""
                stats_label.update(f"🔄 {message}{progress_text}...")
            except Exception:
                pass
            
            # 优先使用Textual集成的加载动画
            from src.ui.components.textual_loading_animation import textual_animation_manager
            
            if textual_animation_manager.show_default(message):
                logger.debug(f"{get_global_i18n().t('common.show_loading_animation')}: {message}")
                return
            
            # 回退到原有的加载动画组件
            from src.ui.components.loading_animation import animation_manager
            animation_manager.show_default(message)
            logger.debug(f"{get_global_i18n().t('common.show_classicle_animation')}: {message}")
            
        except ImportError:
            logger.warning(get_global_i18n().t("common.abort_animation"))
        except Exception as e:
            logger.error(f"{get_global_i18n().t('common.animation_failed')}: {e}")
    
    def _hide_loading_animation(self) -> None:
        """隐藏加载动画"""
        try:
            # 原生 LoadingIndicator：隐藏
            try:
                if hasattr(self, "loading_indicator") and self.loading_indicator:
                    self.loading_indicator.display = False
            except Exception:
                pass

            # 优先使用Textual集成的加载动画
            from src.ui.components.textual_loading_animation import textual_animation_manager
            
            if textual_animation_manager.hide_default():
                logger.debug(get_global_i18n().t("common.hide_animation"))
                return
            
            # 回退到原有的加载动画组件
            from src.ui.components.loading_animation import animation_manager
            animation_manager.hide_default()
            logger.debug(get_global_i18n().t("common.hide_classicle_animation"))
            
        except ImportError:
            logger.warning(get_global_i18n().t("common.abort_hide_animation"))
        except Exception as e:
            logger.error(f"{get_global_i18n().t("common.hide_failed")}: {e}")

    def action_clear_search_params(self) -> None:
        """清除搜索参数"""
        self._search_keyword = ""
        self._similar_search_core = ""
        self._normalized_search_keyword = ""
        self._search_format = "all"
        self._search_author = "all"
        self._library_filter = None
        self.query_one("#sort-key-radio", Select).value = "last_read"
        self.query_one("#sort-order-radio", Select).value = "desc"
        self.query_one("#bookshelf-search-input", Input).value = ""
        self.query_one("#bookshelf-search-input", Input).placeholder = get_global_i18n().t("bookshelf.search_placeholder")
        self.query_one("#bookshelf-format-filter", Select).value = "all"
        self.query_one("#bookshelf-source-filter", Select).value = "all"
        # 重新加载书籍数据以应用清除的搜索条件
        self._load_books()

    def action_jump_to(self) -> None:
        self._show_jump_dialog()

    def action_open_recycle_bin(self) -> None:
        """H键 - 打开回收站"""
        self._show_recycle_bin()

    def action_open_library_filter(self) -> None:
        """f键 - 打开书库高级筛选"""
        self._show_library_filter()

    def _show_recycle_bin(self) -> None:
        """打开回收站；关闭后若有恢复操作则强制刷新书库。"""
        from src.ui.dialogs.recycle_bin_dialog import RecycleBinDialog

        def on_close(result: Optional[Dict[str, Any]]) -> None:
            if result and result.get("refresh"):
                try:
                    self.clear_cache()
                except Exception:
                    pass
                self._last_search_params = "__force_reload__"
                self._current_page = 1
                self._load_books(
                    self._search_keyword, self._search_format, self._search_author
                )

        self.app.push_screen(
            RecycleBinDialog(self.theme_manager, self.bookshelf), on_close
        )

    def _show_library_filter(self) -> None:
        """打开高级筛选；确定后把条件应用到书库列表。"""
        from src.ui.dialogs.library_filter_dialog import LibraryFilterDialog

        def on_close(result: Optional[Dict[str, Any]]) -> None:
            if result is None:
                return
            condition_data = result.get("filter")
            self._library_filter = (
                LibraryFilter.from_dict(condition_data) if condition_data else None
            )
            self.clear_cache()
            self._last_search_params = "__force_reload__"
            self._current_page = 1
            self._load_books(
                self._search_keyword, self._search_format, self._search_author
            )

        self.app.push_screen(
            LibraryFilterDialog(self.theme_manager, self._library_filter), on_close
        )

    @staticmethod
    def _library_signature(all_books: List[Any]) -> str:
        """根据书库内容生成签名，书籍增删或改名后签名自动变化。"""
        import hashlib
        digest = hashlib.blake2b(digest_size=16)
        for book in all_books:
            digest.update(str(getattr(book, "path", "") or "").encode("utf-8", "ignore"))
            digest.update(b"\0")
            digest.update(str(getattr(book, "title", "") or "").encode("utf-8", "ignore"))
            digest.update(b"\n")
        return digest.hexdigest()

    def _compute_similar_groups(self, threshold: float,
                                all_books: List[Any]) -> List[Any]:
        """计算（或复用缓存的）相似书名分组，同步函数，供后台线程调用。"""
        from src.core.similar_books_grouper import find_similar_book_groups

        self._similar_threshold = threshold
        cache_key = (self._library_signature(all_books), round(threshold, 2))
        cached = self._similar_groups_cache.get(cache_key)
        if cached is not None:
            self.logger.debug(f"相似书名分组缓存命中: {len(cached)} 组")
            return cached
        groups = find_similar_book_groups(all_books, threshold)
        if len(self._similar_groups_cache) >= 6:
            self._similar_groups_cache.clear()
        self._similar_groups_cache[cache_key] = groups
        self.logger.info(
            f"相似书名分组完成: 阈值 {threshold:.0%}, {len(groups)} 组（缓存未命中）"
        )
        return groups

    def _push_similar_dialog(self, groups: List[Any], threshold: float,
                             all_books: List[Any],
                             staging_state: Optional[Dict[str, Any]] = None) -> None:
        """打开相似分组弹窗，并注入重新分组、进度保存两个回调。

        弹窗不直接依赖书籍数据源：重算与落盘都由书库页完成。
        """
        from src.ui.dialogs.duplicate_books_dialog import DuplicateBooksDialog
        from src.utils import similar_staging

        signature = self._library_signature(all_books)

        def regroup(new_threshold: float) -> List[Any]:
            new_groups = self._compute_similar_groups(new_threshold, all_books)
            similar_staging.save(new_groups, new_threshold, signature)
            return new_groups

        def save_progress(current_groups: List[Any], current_threshold: float,
                           state: Dict[str, Any]) -> bool:
            return similar_staging.save(
                current_groups, current_threshold, signature, state
            )

        def on_group_close(result: Optional[Dict[str, Any]]) -> None:
            if result and result.get("refresh"):
                # 书库已变动，旧快照签名不再可信
                similar_staging.clear()
                self._similar_groups_cache.clear()
                self._invalidate_books_cache()
                self._refresh_bookshelf()

        self.app.push_screen(
            DuplicateBooksDialog(
                self.theme_manager, groups, mode="similar",
                regroup_callback=regroup, current_threshold=threshold,
                save_progress_callback=save_progress,
                staging_state=staging_state,
            ),
            on_group_close,
        )

    def _show_similar_books(self) -> None:
        """打开相似书名分组：优先内存缓存，其次磁盘快照，最后才扫描全库。"""
        import asyncio

        t = get_global_i18n().t
        all_books = list(self.bookshelf.books.values())
        threshold = self._similar_threshold
        signature = self._library_signature(all_books)
        cache_key = (signature, round(threshold, 2))

        cached = self._similar_groups_cache.get(cache_key)
        if cached is not None:
            self.logger.debug("相似书名分组内存缓存命中，直接打开")
            self.notify(t("similar_books.cache_hit"), timeout=2)
            self._push_similar_dialog(cached, threshold, all_books)
            return

        # 切过页面 / 重启应用后内存缓存失效，尝试恢复上次落盘的分组与进度
        from src.utils import similar_staging
        # 一次性迁移：旧版本曾把相似分组误写进去重暂存，会污染「继续上次去重」
        similar_staging.migrate_legacy(signature)
        snapshot = similar_staging.load()
        if snapshot and similar_staging.matches(snapshot, signature, threshold):
            try:
                groups, state = similar_staging.restore(snapshot, all_books)
            except Exception as exc:
                self.logger.error(f"恢复相似分组快照失败: {exc}")
                groups, state = [], {}
            if groups:
                self._similar_groups_cache[cache_key] = groups
                self.logger.info(f"相似分组快照恢复: {len(groups)} 组")
                self.notify(
                    t("similar_books.restored", groups_count=len(groups)),
                    timeout=3,
                )
                self._push_similar_dialog(groups, threshold, all_books, state)
                return
            similar_staging.clear()

        self._show_loading_animation(t("similar_books.computing"), progress=30)

        async def worker() -> None:
            try:
                groups = await asyncio.to_thread(
                    self._compute_similar_groups, threshold, all_books
                )
            except Exception as exc:
                self.logger.error(f"相似书名分组失败: {exc}")
                self.notify(str(exc), severity="error")
                return
            if not groups:
                self.notify(t("similar_books.no_result"), severity="warning")
                return
            similar_staging.save(groups, threshold, signature)
            self.notify(
                t("similar_books.done", groups_count=len(groups)),
                severity="information",
            )
            self.notify(t("similar_books.notice"), severity="warning", timeout=8)
            self._push_similar_dialog(groups, threshold, all_books)

        self.app.run_worker(
            worker(), name="similar-books-worker", exclusive=True,
            group="similar-books",
        )

    def action_add_book(self) -> None:
        """a键 - 添加书籍"""
        if getattr(self.app, "has_permission", lambda k: True)("bookshelf.add_book"):
            self._show_add_book_dialog()
        else:
            self.notify(get_global_i18n().t("bookshelf.np_add_books"), severity="warning")

    def action_scan_directory(self) -> None:
        """D键 - 扫描目录"""
        if getattr(self.app, "has_permission", lambda k: True)("bookshelf.scan_directory"):
            self._show_scan_directory_dialog()
        else:
            self.notify(get_global_i18n().t("bookshelf.np_scan_directory"), severity="warning")

    def action_search_book(self) -> None:
        """s键 - 搜索"""
        if getattr(self.app, "has_permission", lambda k: True)("bookshelf.read"):
            self._show_search_dialog()
        else:
            self.notify(get_global_i18n().t("bookshelf.np_search"), severity="warning")

    def action_sort_books(self) -> None:
        """r键 - 排序"""
        if getattr(self.app, "has_permission", lambda k: True)("bookshelf.read"):
            self._show_sort_menu()
        else:
            self.notify(get_global_i18n().t("bookshelf.np_sort"), severity="warning")

    def action_batch_ops(self) -> None:
        """l键 - 批量操作"""
        if getattr(self.app, "has_permission", lambda k: True)("bookshelf.delete_book"):
            self._show_batch_ops_menu()
        else:
            self.notify(get_global_i18n().t("bookshelf.np_opts"), severity="warning")

    def action_get_books(self) -> None:
        """g键 - 获取书籍"""
        if getattr(self.app, "has_permission", lambda k: True)("bookshelf.get_books"):
            self._get_books()
        else:
            self.notify(get_global_i18n().t("bookshelf.np_get_books"), severity="warning")

    def action_refresh_bookshelf(self) -> None:
        """f键 - 刷新书架"""
        if getattr(self.app, "has_permission", lambda k: True)("bookshelf.read"):
            self._refresh_bookshelf()
        else:
            self.notify(get_global_i18n().t("bookshelf.np_refresh"), severity="warning")

    def action_delete_book(self) -> None:
        """d键 - 删除当前焦点所在的书籍"""
        table = self.query_one("#books-table", DataTable)
        current_row_index = getattr(table, 'cursor_row', None)
        
        if current_row_index is not None and 0 <= current_row_index < len(table.rows):
            start_index = (self._current_page - 1) * self._books_per_page
            book_index = start_index + current_row_index
            if 0 <= book_index < len(self._all_books):
                book = self._all_books[book_index]
                if getattr(self.app, "has_permission", lambda k: True)("bookshelf.delete_book"):
                    self._delete_book(book.path)
                else:
                    self.notify(get_global_i18n().t("bookshelf.np_delete"), severity="warning")

    def action_copy_title(self) -> None:
        """y键 - 复制当前焦点书籍标题"""
        self._copy_focused_book_title()

    def action_preview_book(self) -> None:
        """v键 - 预览当前焦点书籍（前2000字）"""
        table = self.query_one("#books-table", DataTable)
        current_row_index = getattr(table, 'cursor_row', None)
        
        if current_row_index is not None and 0 <= current_row_index < len(table.rows):
            # 获取当前行对应的书籍
            start_index = (self._current_page - 1) * self._books_per_page
            book_index = start_index + current_row_index
            if 0 <= book_index < len(self._all_books):
                book = self._all_books[book_index]
                self._preview_book(book.path)

    def action_find_similar(self) -> None:
        """T 键 - 在书库内搜索当前光标书籍的其他章节（同类搜索）。

        取当前行书名，用与合并模式相同的规范化规则提取核心书名键，然后按
        【键完全相等】过滤书库。等价于「把书名关键字复制到搜索框」，但用
        精确键匹配而非子串匹配，避免短名误命中大量无关书。
        """
        table = self.query_one("#books-table", DataTable)
        row = getattr(table, 'cursor_row', None)
        if row is None or not (0 <= row < len(table.rows)):
            self.notify(get_global_i18n().t('common.find_similar_no_row'), severity="warning")
            return
        start_index = (self._current_page - 1) * self._books_per_page
        idx = start_index + row
        if not (0 <= idx < len(self._all_books)):
            return
        book = self._all_books[idx]
        raw_title = (getattr(book, 'title', '') or '').strip()
        if not raw_title:
            return
        core = normalize_book_title(raw_title)
        if not core:
            self.notify(get_global_i18n().t('common.find_similar_no_key'), severity="warning")
            return

        # 进入同类搜索模式：更新搜索框作为可视提示，重置分页并重新加载
        self._similar_search_core = core
        self._search_keyword = raw_title
        self._normalized_search_keyword = raw_title
        try:
            search_input = self.query_one("#bookshelf-search-input", Input)
            search_input.value = raw_title
        except Exception:
            pass
        self._current_page = 1
        self._load_books(raw_title, self._search_format, self._search_author, from_search=True)
        count = len(self._all_books)
        self.notify(
            get_global_i18n().t('common.find_similar_result', title=core, count=count),
            severity="information",
        )

    def action_view_current_file(self) -> None:
        """f键 - 查看当前焦点书籍的文件"""
        table = self.query_one("#books-table", DataTable)
        current_row_index = getattr(table, 'cursor_row', None)

        if current_row_index is not None and 0 <= current_row_index < len(table.rows):
            # 获取当前行对应的书籍
            start_index = (self._current_page - 1) * self._books_per_page
            book_index = start_index + current_row_index
            if 0 <= book_index < len(self._all_books):
                book = self._all_books[book_index]
                if getattr(self.app, "has_permission", lambda k: True)("bookshelf.view_file"):
                    self._view_file(book.path)
                else:
                    self.notify(get_global_i18n().t("bookshelf.np_view_file"), severity="warning")

    def action_open_in_browser(self) -> None:
        """b键 - 使用浏览器打开当前焦点所在行的书籍"""
        table = self.query_one("#books-table", DataTable)
        current_row_index = getattr(table, 'cursor_row', None)

        if current_row_index is None or current_row_index < 0 or current_row_index >= len(table.rows):
            self.notify(get_global_i18n().t("bookshelf.no_books"), severity="warning")
            return

        # 获取当前行对应的书籍
        start_index = (self._current_page - 1) * self._books_per_page
        book_index = start_index + current_row_index
        if 0 <= book_index < len(self._all_books):
            book = self._all_books[book_index]
            self.logger.info(f"按b键在浏览器中打开书籍: {book.path}")
            if getattr(self.app, "has_permission", lambda k: True)("bookshelf.read"):
                self._open_book_in_browser(book.path)
            else:
                self.notify(get_global_i18n().t("bookshelf.np_read"), severity="warning")

    def action_toggle_smart_search(self) -> None:
        """g键 - 切换智能搜索开关"""
        try:
            smart_search_switch = self.query_one("#bookshelf-smart-search-switch")
            # 切换开关状态
            smart_search_switch.value = not smart_search_switch.value
            status_text = get_global_i18n().t('crawler.smart_search_on') if smart_search_switch.value else get_global_i18n().t('crawler.smart_search_off')
            self.notify(status_text, severity="information")
        except Exception as e:
            logger.error(f"切换智能搜索开关失败: {e}")

    def _preview_book(self, book_path: str) -> None:
        """预览书籍内容（统一书籍视图的预览页，可切详情 / 查看文件）。"""
        try:
            dialog = self._build_book_preview_dialog(book_path)
            if dialog is None:
                return
            self.app.push_screen(dialog)
        except Exception as e:
            self.logger.error(f"预览书籍失败: {e}")
            self.notify(f"{get_global_i18n().t('crawler.preview_failed')}: {str(e)}", severity="error")

    def _build_book_preview_dialog(self, book_path: str):
        """构建书籍预览视图（保留方法名以兼容既有调用）。"""
        from src.ui.utils.book_view_utils import make_book_view_dialog

        if not os.path.exists(book_path):
            self.notify(get_global_i18n().t('common.file_not_exist'), severity="warning")
            return None
        if self.bookshelf.get_book(book_path) is None:
            self.notify(get_global_i18n().t("common.book_not_found"), severity="error")
            return None

        data = self._build_book_view_data(book_path)
        if not data.content.strip():
            self.notify(get_global_i18n().t("crawler.preview_empty"), severity="information")
            return None
        return make_book_view_dialog(data, self.theme_manager, "preview")

    # 分页导航方法
    def _recompute_total_pages(self) -> None:
        """根据已加载的书籍列表重新计算总页数。

        挂载时书架数据可能尚未就绪，_total_pages 被算成 1，
        导致翻页闸门 self._current_page < self._total_pages 永远不成立而卡住。
        每次翻页前用最新 _all_books 重算即可避免。
        """
        try:
            books = getattr(self, "_all_books", None)
            if books is not None:
                self._total_pages = max(
                    1,
                    (len(books) + self._books_per_page - 1) // self._books_per_page,
                )
        except Exception:
            pass

    def _go_to_first_page(self) -> bool:
        """跳转到第一页"""
        self._pending_page_cursor = None
        self._recompute_total_pages()
        if self._current_page != 1:
            self._current_page = 1
            self._pending_page_cursor = "first"
            self._load_current_page()
            self._update_pagination_controls()
            return True
        return False

    def _go_to_prev_page(self) -> bool:
        """跳转到上一页"""
        self._pending_page_cursor = None
        self._recompute_total_pages()
        if self._current_page > 1:
            self._current_page -= 1
            self._pending_page_cursor = "last"
            self._load_current_page()
            self._update_pagination_controls()
            return True
        return False

    def _go_to_next_page(self) -> bool:
        """跳转到下一页"""
        self._pending_page_cursor = None
        self._recompute_total_pages()
        if self._current_page < self._total_pages:
            self._current_page += 1
            self._pending_page_cursor = "first"
            self._load_current_page()
            self._update_pagination_controls()
            return True
        return False

    def _go_to_last_page(self) -> bool:
        """跳转到最后一页"""
        self._pending_page_cursor = None
        self._recompute_total_pages()
        if self._current_page != self._total_pages:
            self._current_page = self._total_pages
            self._pending_page_cursor = "last"
            self._load_current_page()
            self._update_pagination_controls()
            return True
        return False

    def action_next_page(self) -> bool:
        """供 BoardView 边界翻页回调调用（需返回是否真翻页）。"""
        return self._go_to_next_page()

    def action_prev_page(self) -> bool:
        """供 BoardView 边界翻页回调调用（需返回是否真翻页）。"""
        return self._go_to_prev_page()

    def _show_jump_dialog(self) -> None:
        """显示跳转页码对话框"""
        def handle_jump_result(result: Optional[str]) -> None:
            """处理跳转结果"""
            if result and result.strip():
                try:
                    page_num = int(result.strip())
                    if 1 <= page_num <= self._total_pages:
                        if page_num != self._current_page:
                            self._current_page = page_num
                            self._load_books(self._search_keyword, self._search_format, self._search_author)
                    else:
                        self.notify(
                            get_global_i18n().t("batch_ops.page_error_info", pages=self._total_pages), 
                            severity="error"
                        )
                except ValueError:
                    self.notify(get_global_i18n().t("batch_ops.page_error"), severity="error")
        
        # 导入并显示页码输入对话框
        from src.ui.dialogs.input_dialog import InputDialog
        dialog = InputDialog(
            self.theme_manager,
            title=get_global_i18n().t("bookshelf.jump_to"),
            prompt=f"{get_global_i18n().t('batch_ops.type_num')} (1-{self._total_pages})",
            placeholder=f"{get_global_i18n().t('batch_ops.current')}: {self._current_page}/{self._total_pages}"
        )
        self.app.push_screen(dialog, handle_jump_result)

    def _update_pagination_buttons(self) -> None:
        """更新分页按钮状态"""
        try:
            # 更新分页信息显示
            page_label = self.query_one("#page-info", Label)
            page_label.update(get_global_i18n().t('bookshelf.page_info', page=self._current_page, total_pages=self._total_pages, total_books=len(self._all_books)))
            
            # 更新分页按钮状态
            first_btn = self.query_one("#first-page-btn", Button)
            prev_btn = self.query_one("#prev-page-btn", Button) 
            next_btn = self.query_one("#next-page-btn", Button)
            last_btn = self.query_one("#last-page-btn", Button)
            
            first_btn.disabled = self._current_page <= 1
            prev_btn.disabled = self._current_page <= 1
            next_btn.disabled = self._current_page >= self._total_pages
            last_btn.disabled = self._current_page >= self._total_pages
        except Exception as e:
            self.logger.error(f"更新分页按钮状态失败: {e}")

    def _filter_signature(self) -> str:
        """当前高级筛选条件的签名（参与搜索参数与缓存键，避免条件切换后命中旧缓存）"""
        condition = getattr(self, "_library_filter", None)
        if not condition or condition.is_empty():
            return "all"
        parts = list(condition.active_keys())
        if condition.categories:
            parts.append("categories=" + ",".join(condition.categories))
        return "|".join(parts)

    def _get_cache_key(self) -> str:
        """生成缓存键"""
        return (f"{self._search_keyword}_{self._search_format}_{self._search_author}_"
                f"{self._filter_signature()}")

    def _invalidate_books_cache(self) -> None:
        """清除书籍缓存并重置搜索参数，强制下次 _load_books 完全重新加载"""
        self._books_cache.clear()
        self._similar_groups_cache.clear()
        self._last_cache_key = ""
        self._cache_timestamp = 0
        # 重置上次搜索参数，确保 _load_books 不会命中 page_change_only 分支
        self._last_search_params = ""
        self._all_books = []
        self.logger.debug("书籍缓存已清除，下次加载将完全重新获取数据")

    def _load_books_from_cache(self, cache_key: str) -> Optional[List[Book]]:
        """从缓存加载书籍数据"""
        import time
        import sys
        current_time = time.time()
        
        # 检查缓存是否有效
        if cache_key in self._books_cache:
            # 检查缓存是否过期
            if current_time - self._cache_timestamp < self._cache_ttl:
                self._cache_hits += 1
                self.logger.debug(f"缓存命中: {cache_key}, 命中率: {self._get_cache_hit_rate():.2%}")
                return self._books_cache[cache_key]
            else:
                # 缓存过期，移除
                del self._books_cache[cache_key]
                self.logger.debug(f"缓存过期已移除: {cache_key}")
        
        self._cache_misses += 1
        self.logger.debug(f"缓存未命中: {cache_key}, 命中率: {self._get_cache_hit_rate():.2%}")
        return None

    def _save_books_to_cache(self, cache_key: str, books: List[Book]) -> None:
        """保存书籍数据到缓存"""
        import time
        import sys
        
        # 检查内存使用情况，如果超过限制则自动清理
        if self._check_cache_memory_limit() and self._books_cache:
            self.auto_clean_cache(target_memory_mb=50.0)
            
            # 如果清理后仍然超过限制，使用淘汰策略
            if self._check_cache_memory_limit():
                self._evict_cache_entries()
        
        # 保存到缓存
        self._books_cache[cache_key] = books
        self._cache_timestamp = time.time()
        self._last_cache_key = cache_key
        self.logger.debug(f"缓存已保存: {cache_key}, 缓存大小: {len(self._books_cache)}")
        
        # 记录缓存统计
        stats = self.get_cache_stats()
        if stats['memory_usage_mb'] > 10.0:
            self.logger.info(f"缓存统计: {stats['total_entries']} 个条目, {stats['memory_usage_mb']:.2f}MB, 命中率: {stats['hit_rate']:.2%}")
    
    def _get_cache_hit_rate(self) -> float:
        """获取缓存命中率"""
        total = self._cache_hits + self._cache_misses
        return self._cache_hits / total if total > 0 else 0.0
    
    def _check_cache_memory_limit(self) -> bool:
        """检查是否超过内存限制"""
        import sys
        # 估算缓存占用的内存
        cache_size = sum(sys.getsizeof(book_list) for book_list in self._books_cache.values())
        return cache_size > self._cache_memory_limit or len(self._books_cache) > self._cache_max_size
    
    def _evict_cache_entries(self) -> None:
        """根据淘汰策略移除缓存条目"""
        if self._cache_eviction_policy == "lru":
            # LRU策略：移除最久未使用的缓存
            # 这里简化实现，移除最早的缓存条目
            if self._books_cache:
                oldest_key = next(iter(self._books_cache.keys()))
                del self._books_cache[oldest_key]
                self.logger.debug(f"LRU缓存淘汰: {oldest_key}")
        elif self._cache_eviction_policy == "random":
            # 随机移除一个缓存条目
            import random
            if self._books_cache:
                random_key = random.choice(list(self._books_cache.keys()))
                del self._books_cache[random_key]
                self.logger.debug(f"随机缓存淘汰: {random_key}")
    
    def clear_cache(self) -> None:
        """清空缓存"""
        self._books_cache.clear()
        self._cache_hits = 0
        self._cache_misses = 0
        self.logger.debug("缓存已清空")
    
    def get_cache_stats(self) -> Dict[str, Any]:
        """获取缓存统计信息"""
        import sys
        cache_size = sum(sys.getsizeof(book_list) for book_list in self._books_cache.values())
        return {
            "total_entries": len(self._books_cache),
            "memory_usage_bytes": cache_size,
            "memory_usage_mb": cache_size / (1024 * 1024),
            "hits": self._cache_hits,
            "misses": self._cache_misses,
            "hit_rate": self._get_cache_hit_rate(),
            "max_size": self._cache_max_size,
            "memory_limit_mb": self._cache_memory_limit / (1024 * 1024),
            "eviction_policy": self._cache_eviction_policy
        }
    
    def auto_clean_cache(self, target_memory_mb: float = 50.0) -> None:
        """自动清理缓存到目标内存大小"""
        import sys
        current_memory = sum(sys.getsizeof(book_list) for book_list in self._books_cache.values()) / (1024 * 1024)
        
        if current_memory <= target_memory_mb:
            self.logger.debug(f"当前缓存内存使用: {current_memory:.2f}MB, 无需清理")
            return
        
        target_bytes = target_memory_mb * 1024 * 1024
        entries_to_remove = []
        current_total = 0
        
        # 计算需要移除的缓存条目
        for key, book_list in self._books_cache.items():
            entry_size = sys.getsizeof(book_list)
            if current_total + entry_size > target_bytes:
                entries_to_remove.append(key)
            else:
                current_total += entry_size
        
        # 移除超出限制的缓存
        for key in entries_to_remove:
            del self._books_cache[key]
        
        self.logger.debug(f"自动清理缓存: 移除 {len(entries_to_remove)} 个条目, 内存从 {current_memory:.2f}MB 降至 {current_total / (1024 * 1024):.2f}MB")