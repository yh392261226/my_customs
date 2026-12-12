"""
应用程序主界面
"""


from typing import Dict, Any, Optional, List

import os
from typing import Optional
from textual.app import App, ComposeResult
# 早期猴子补丁 Textual 框架默认 CSS 中的 hatch 行，避免 $panel 类型冲突
try:
    import textual.app as _txt_app_mod
    _def_css = getattr(_txt_app_mod.App, "DEFAULT_CSS", "")
    if isinstance(_def_css, str) and "hatch: right $panel;" in _def_css:
        _txt_app_mod.App.DEFAULT_CSS = _def_css.replace("hatch: right $panel;", "hatch: right #2f2f2f 40%;")
except Exception:
    pass
from textual.binding import Binding
from textual.containers import Container
from textual.screen import Screen, ModalScreen
from textual.widgets import Header, Footer, OptionList, RichLog, DataTable
from textual import on, events
from src.ui.widgets.board_view import BoardView
import asyncio
from textual.message import Message
from typing import Optional as _Optional
import asyncio as _asyncio

from src.ui.screens.welcome_screen import WelcomeScreen
from src.ui.screens.web_reader_screen import WebReaderScreen
from src.ui.screens.reader_screen import ReaderScreen
from src.ui.screens.bookshelf_screen import BookshelfScreen
from src.ui.screens.settings_screen import SettingsScreen
from src.ui.screens.help_screen import HelpScreen
from src.ui.screens.statistics_screen import StatisticsScreen
from src.ui.screens.boss_key_screen import BossKeyScreen
from src.ui.screens.file_explorer_screen import FileExplorerScreen
from src.core.bookshelf import Bookshelf
from src.core.database_manager import DatabaseManager
from src.core.statistics_direct import StatisticsManagerDirect
from src.config.config_manager import ConfigManager
from src.locales.i18n import I18n
from src.locales.i18n_manager import init_global_i18n, get_global_i18n, t
from src.themes.theme_manager import ThemeManager
from src.utils.logger import LoggerSetup
from src.core.bookshelf import Bookshelf
from src.core.statistics import StatisticsManager
from src.config.settings.setting_registry import SettingRegistry
from src.config.settings.setting_factory import initialize_settings_registry
from src.ui.messages import RefreshBookshelfMessage, RequestPasswordMessage, RefreshContentMessage
from src.ui.styles.quick_fix_isolation import reset_quick_isolation
from src.ui.utils.button_shortcut_tooltip import install_button_shortcut_tooltips

from src.utils.logger import get_logger
from src.utils.logger import get_recent_memory_logs, is_file_logging_enabled

logger = get_logger(__name__)

# 全局按钮快捷键 tooltip：在所有屏幕/对话框的按钮上自动提示对应快捷键
try:
    install_button_shortcut_tooltips()
except Exception as _e:  # pragma: no cover - 该补丁失败不应影响应用启动
    logger.debug(f"按钮快捷键提示安装失败（可忽略）：{_e}")

class ThemeSelectScreen(ModalScreen[str]):
    """App 内主题选择器：列出 ThemeManager 中的所有主题名"""
    def __init__(self, options: list[str]) -> None:
        super().__init__()
        self._options = options
        # 预览状态
        self._original_theme: Optional[str] = None
        self._last_previewed: Optional[str] = None
        self._confirmed: bool = False
        self._ready: bool = False  # 挂载完成标志，抑制初始化期间的预览触发

    def compose(self) -> ComposeResult:
        # 仅传入字符串选项，避免旧版 OptionList 对 (label, id) 的不兼容
        return (yield OptionList(*self._options, id="theme-option-list"))

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:  # type: ignore[attr-defined]
        # 选择后关闭弹窗并返回主题名（从 prompt 读取字符串）
        # 标记已确认，退出时不回滚
        self._confirmed = True
        try:
            self.dismiss(str(getattr(event, "option", getattr(event, "prompt", None)).prompt))
        except Exception:
            try:
                # 一些版本事件结构不同，直接取 option.prompt 或 prompt
                if hasattr(event, "option") and hasattr(event.option, "prompt"):
                    self.dismiss(str(event.option.prompt))
                elif hasattr(event, "prompt"):
                    self.dismiss(str(event.prompt))
                else:
                    self.dismiss(None)
            except Exception:
                self.dismiss(None)

    def on_key(self, event: events.Key) -> None:
        """按键事件处理"""
        if event.key == "escape":
            # 未确认直接退出时，回滚主题
            try:
                if not self._confirmed and self._original_theme:
                    app = getattr(self, "app", None)
                    if app and hasattr(app, "_apply_theme_runtime"):
                        app._apply_theme_runtime(self._original_theme, notify=False, preview=True)
            except Exception:
                pass
            self.dismiss(None)
            event.stop()

    def on_mount(self) -> None:
        """挂载时记录进入前的主题，供取消时回滚；并定位到当前真实使用的主题"""
        try:
            app = getattr(self, "app", None)
            if app and hasattr(app, "theme_manager"):
                # 优先取 Textual App 实际应用的主题（"真实在用的"），回退到 theme_manager 记录
                current = None
                try:
                    current = getattr(app, "theme", None)
                except Exception:
                    current = None
                if not current:
                    current = app.theme_manager.get_current_theme_name()
                self._original_theme = current
        except Exception:
            self._original_theme = None

        # 将主题列表高度限制为 3 行，避免预览时遮挡内容
        try:
            ol = self.query_one("#theme-option-list")
            if hasattr(ol, "styles"):
                try:
                    ol.styles.height = 3
                except Exception:
                    pass
                try:
                    setattr(ol.styles, "max_height", 3)
                except Exception:
                    pass
        except Exception:
            pass

        # 定位到当前真实使用的主题，方便用户选择
        # 参考 ThemeFilterScreen 的实现：通过 highlighted 属性赋值设置高亮
        try:
            current = self._original_theme
            ol = self.query_one("#theme-option-list")
            if current and current in self._options:
                idx = self._options.index(current)
                # 先标记当前主题为已预览，避免 highlight 触发的事件重复应用主题
                self._last_previewed = current
                # 使用 highlighted 属性赋值（Textual OptionList 的标准做法）
                try:
                    ol.highlighted = idx
                except Exception:
                    # 兜底：尝试 highlight 方法（旧版本兼容）
                    try:
                        if hasattr(ol, "highlight"):
                            ol.highlight(idx)
                    except Exception:
                        pass
        except Exception:
            pass

        # 延迟开启预览，避免挂载期间触发的 highlight 事件导致不必要的主题切换
        try:
            self.call_after_refresh(lambda: setattr(self, "_ready", True))
        except Exception:
            self._ready = True

    def on_unmount(self) -> None:
        """关闭弹窗时，如未确认则回滚到进入前的主题"""
        try:
            if not self._confirmed and self._original_theme:
                app = getattr(self, "app", None)
                if app and hasattr(app, "_apply_theme_runtime"):
                    app._apply_theme_runtime(self._original_theme, notify=False, preview=True)
        except Exception:
            pass

    def on_option_list_option_highlighted(self, event) -> None:  # type: ignore[override]
        """移动高亮即预览主题（临时应用，不持久化）"""
        # 挂载初始化期间抑制预览，避免默认/手动 highlight 触发不必要的主题切换
        if not self._ready:
            return
        try:
            # 尽量兼容不同版本事件结构
            name = None
            if hasattr(event, "option") and hasattr(event.option, "prompt"):
                name = str(event.option.prompt)
            elif hasattr(event, "prompt"):
                name = str(event.prompt)
            elif hasattr(event, "option") and hasattr(event.option, "value"):
                name = str(event.option.value)
            if not name:
                return
            if name == self._last_previewed:
                return
            app = getattr(self, "app", None)
            if app and hasattr(app, "_apply_theme_runtime"):
                app._apply_theme_runtime(name, notify=False, preview=True)
                self._last_previewed = name
        except Exception:
            pass

class NewReaderApp(App[None]):
    """NewReader应用程序主类"""
    
    TITLE = None
    SUB_TITLE = None
    
    # 预置 $panel 为百分比，满足 hatch 语义（方向 + 百分比）
    CSS = "$panel: 40%;"
    CSS_PATH = ["styles/common.tcss", "styles/filter_bar.tcss"]
    # 仅前置 $panel 定义，保持父类 DEFAULT_CSS 原样
    DEFAULT_CSS = (getattr(App, "DEFAULT_CSS", "") or "").replace("hatch: right $panel;", "hatch: right #2f2f2f 40%;")

    BINDINGS = [
        Binding("q", "quit", get_global_i18n().t('app.bindings.quit')),
        Binding("h", "show_help", get_global_i18n().t('common.help')),
        Binding("k", "show_bookshelf", get_global_i18n().t('common.bookshelf')),
        Binding("s", "show_settings", get_global_i18n().t('common.settings')),
        Binding("c", "show_statistics", get_global_i18n().t('common.statistics')),
        Binding("/", "boss_key", get_global_i18n().t('common.boss_key')),
        Binding("t", "pick_theme", get_global_i18n().t('common.theme')),
        Binding("escape", "back", get_global_i18n().t('app.bindings.back')),
        Binding("ctrl+a", "toggle_focus", get_global_i18n().t('common.focus_mode'), priority=True),
        Binding("V", "toggle_view", "表格⇄看板"),
        Binding("H", "open_recycle_bin", get_global_i18n().t('recycle_bin.open')),
        Binding("L", "view_logs", get_global_i18n().t('common.view_log')),
        Binding("O", "show_operation_history", get_global_i18n().t('operation_history.open')),
        Binding("J", "show_task_center", get_global_i18n().t('task_center.open')),
    ]
    
    def __init__(self, config_manager: ConfigManager, book_file: Optional[str] = None, cli_password: Optional[str] = None):
        """
        初始化应用程序
        
        Args:
            config_manager: 配置管理器实例
            book_file: 可选，直接打开的小说文件路径
        """
        super().__init__()
        
        # 初始化配置管理器
        self.config_manager = config_manager
        self.book_file = book_file
        self.cli_password = cli_password
        
        # 初始化国际化支持
        config = self.config_manager.get_config()
        locale_dir = os.path.join(os.path.dirname(__file__), "..", "locales")
        # 优先使用设置中心的 advanced.language，其次回退到 app.language，最后默认 zh_CN
        default_locale = config.get("advanced", {}).get("language", config.get("app", {}).get("language", "zh_CN"))
        
        # 初始化全局i18n实例
        init_global_i18n(locale_dir, default_locale)
        self.i18n = get_global_i18n()
        
        # 设置模块日志
        self.logger = logger
        self.logger.debug(get_global_i18n().t("app.init_start"))
        
        # 初始化主题管理器（统一用 appearance.theme，兼容旧 config["app"]["theme"]）
        theme_name = config.get("appearance", {}).get("theme") or config.get("app", {}).get("theme", "dark")
        self.theme_manager = ThemeManager(theme_name)
        # 初始化书架
        # 获取library路径，如果未配置则使用默认配置中的路径
        library_path = config.get("app", {}).get("library_path", None)
        if library_path is None:
            # 使用默认配置中的路径
            library_path = config.get("paths", {}).get("library", "~/Documents/New_Preader/books")
        self.bookshelf = Bookshelf(library_path, app=self)
        
        # 共享的书籍管理器（后台补索引任务依赖其 _indexing 状态，需全局唯一，
        # 同时被书架屏幕与设置屏幕共用，避免多个实例各自触发索引导致重复）
        from src.core.book_manager import BookManager
        self.book_manager = BookManager(self.bookshelf)
        

        # 初始化数据库管理器
        self.db_manager = DatabaseManager()
        # 伪用户系统：当前用户会话
        self.current_user: Optional[Dict[str, Any]] = None
        
        # 初始化主事件循环变量
        self._main_loop = None
        # 模态弹窗期间抑制加载动画
        self._modal_active: bool = False
        # 密码请求队列：避免重复弹窗（多个解析请求同时等待同一个密码输入）
        self._password_waiters: list = []
        
        # 初始化统计管理器
        self.statistics_manager = StatisticsManagerDirect(self.db_manager)
        
        # 初始化快速样式隔离系统
        try:
            reset_quick_isolation()
            logger.info("快速样式隔离系统已初始化")
        except Exception as e:
            logger.error(f"快速样式隔离系统初始化失败: {e}")
        
        # 初始化书签管理器
        from src.core.bookmark import BookmarkManager
        self.bookmark_manager = BookmarkManager()
        
        # 初始化动画管理器
        from src.ui.components.loading_animation import AnimationManager, AnimationType, SpinnerAnimation
        self.animation_manager = AnimationManager()
        self.animation_manager.set_default_animation(SpinnerAnimation({}))
        
        # 初始化设置系统
        self.settings_registry = SettingRegistry()
        initialize_settings_registry(self.settings_registry)
        
        # 从配置文件加载设置值
        self._load_settings_from_config()
        
        # 更新应用标题
        self._title = get_global_i18n().t("app.name")
        self._sub_title = get_global_i18n().t("app.description")
        
        # 安装所有屏幕
        self.install_screen(WelcomeScreen(self.theme_manager, self.bookshelf), name="welcome")
        self.install_screen(WebReaderScreen(self.theme_manager), name="web_reader")
        self.install_screen(BookshelfScreen(self.theme_manager, self.bookshelf, self.statistics_manager, self.book_manager), name="bookshelf")
        # 创建一个默认的Book对象用于初始化阅读器屏幕
        from src.core.book import Book
        default_book = Book("", get_global_i18n().t("app.default_book"), get_global_i18n().t("common.unknown_author"))
        self.install_screen(ReaderScreen(default_book, self.theme_manager, self.statistics_manager, self.bookmark_manager), name="terminal_reader")
        self.install_screen(SettingsScreen(self.theme_manager, self.config_manager), name="settings")
        self.install_screen(HelpScreen(), name="help")
        self.install_screen(StatisticsScreen(self.theme_manager, self.statistics_manager), name="statistics")
        
        # 安装获取书籍相关屏幕
        from src.ui.screens.get_books_screen import GetBooksScreen
        from src.ui.screens.proxy_list_screen import ProxyListScreen
        from src.ui.screens.novel_sites_management_screen import NovelSitesManagementScreen
        from src.ui.screens.crawler_management_screen import CrawlerManagementScreen
        
        self.install_screen(GetBooksScreen(self.theme_manager), name="get_books")
        self.install_screen(ProxyListScreen(self.theme_manager), name="proxy_list")
        self.install_screen(NovelSitesManagementScreen(self.theme_manager), name="novel_sites_management")
        # 爬取管理屏幕需要动态创建，所以只注册类（Textual 支持注册类/工厂，运行时按 push_screen 传参实例化）
        self.install_screen(CrawlerManagementScreen, name="crawler_management")  # type: ignore[arg-type]
        
        # 安装文件资源管理器屏幕
        self.install_screen(FileExplorerScreen(self.theme_manager, self.bookshelf, self.statistics_manager), name="file_explorer")

        # 安装用户管理屏幕
        from src.ui.screens.users_management_screen import UsersManagementScreen
        self.install_screen(UsersManagementScreen(self.theme_manager, self.db_manager), name="users_management")

        # P4.13：操作历史（任意批次撤销 / 重做 / 详情），O 键全局唤起
        from src.ui.screens.operation_history_screen import OperationHistoryScreen
        self.install_screen(
            OperationHistoryScreen(self.theme_manager, bookshelf=self.bookshelf),
            name="operation_history",
        )

        # P5.15：书库健康面板（统计在 core/library_health.py，屏幕只做展示与跳转）
        from src.ui.screens.library_health_screen import LibraryHealthScreen
        self.install_screen(
            LibraryHealthScreen(self.bookshelf, self.db_manager),
            name="library_health",
        )

        # P8.3：任务中心（BaseTaskScreen 的首个生产子类，J 键全局唤起）
        from src.ui.screens.task_center_screen import TaskCenterScreen
        self.install_screen(
            TaskCenterScreen(self.theme_manager),
            name="task_center",
        )
        
        logger.info(get_global_i18n().t("common.all_screens_installed"))
    
    def _load_settings_from_config(self) -> None:
        """从配置文件加载设置值到设置系统"""
        try:
            config = self.config_manager.get_config()
            
            # 加载阅读设置
            reading_config = config.get("reading", {})
            if "font_size" in reading_config:
                self.settings_registry.set_value("reading.font_size", reading_config["font_size"])
            if "line_spacing" in reading_config:
                self.settings_registry.set_value("reading.line_spacing", reading_config["line_spacing"])
            if "paragraph_spacing" in reading_config:
                self.settings_registry.set_value("reading.paragraph_spacing", reading_config["paragraph_spacing"])
            if "remember_position" in reading_config:
                self.settings_registry.set_value("reading.remember_position", reading_config["remember_position"])
            if "auto_page_turn_interval" in reading_config:
                self.settings_registry.set_value("reading.auto_page_turn_interval", reading_config["auto_page_turn_interval"])
            if "pagination_strategy" in reading_config:
                self.settings_registry.set_value("reading.pagination_strategy", reading_config["pagination_strategy"])
            
            # 加载外观设置
            appearance_config = config.get("appearance", {})
            if "theme" in appearance_config:
                self.settings_registry.set_value("appearance.theme", appearance_config["theme"])
            if "show_icons" in appearance_config:
                self.settings_registry.set_value("appearance.show_icons", appearance_config["show_icons"])
            if "animation_enabled" in appearance_config:
                self.settings_registry.set_value("appearance.animation_enabled", appearance_config["animation_enabled"])
            if "border_style" in appearance_config:
                self.settings_registry.set_value("appearance.border_style", appearance_config["border_style"])
            if "progress_bar_style" in appearance_config:
                self.settings_registry.set_value("appearance.progress_bar_style", appearance_config["progress_bar_style"])
            
            logger.info(get_global_i18n().t("app.loaded_settings"))
            
        except Exception as e:
            logger.error(f"{get_global_i18n().t("app.loaded_settings_failed")}: {e}")

    def _report_python_user_activity(self) -> None:
        """记录本实例的一次终端人为操作（浏览器端与其它实例不经过这里）。"""
        try:
            from src.core.idle_auto_crawl_manager import get_idle_auto_crawl_manager
            get_idle_auto_crawl_manager(self).notify_activity("tui")
        except Exception:
            pass
        # 静置自动去重使用独立计时，只被真实人为操作重置；
        # 自动爬取是后台任务，不会走到这里，因此不算打破静置。
        try:
            from src.core.idle_auto_dedup_manager import get_idle_auto_dedup_manager
            get_idle_auto_dedup_manager(self).notify_activity("tui")
        except Exception:
            pass

    async def on_event(self, event: events.Event) -> None:
        """在所有终端输入事件向下分发前记录人为操作。

        即使某个页面/控件调用了 ``event.stop()``，这里也能收到原始输入事件，
        因此静置计时不会因为当前所在页面不同而漏重置。
        """
        try:
            if (
                isinstance(event, (events.Key, events.MouseEvent, events.Paste))
                and not getattr(event, "is_forwarded", False)
            ):
                self._report_python_user_activity()
        except Exception:
            pass
        await super().on_event(event)

    def compose(self) -> ComposeResult:
        """
        组合应用程序界面
        
        Returns:
            ComposeResult: 组合结果
        """
        yield Header()
        yield Container(id="app-content")
        yield Footer()
    
    def on_mount(self) -> None:
        """应用程序挂载时的回调"""
        # 设置全局 App 实例，供解析线程获取并在 UI 线程弹窗
        try:
            # 引用模块级变量并赋值
            global _app_instance
            _app_instance = self
        except Exception:
            pass
        # 记录主事件循环以便跨线程安全调度
        try:
            import asyncio as _asyncio
            self._main_loop = _asyncio.get_running_loop()
        except Exception:
            self._main_loop = None
        
        # 把 asyncio 默认执行器换成 daemon 版本：退出时不再等待池线程结束，
        # 解决批量去重等后台任务运行期间 Ctrl+C 后卡在 shutdown_default_executor 的问题
        try:
            from src.utils.shutdown_coordinator import shutdown as _shutdown
            _shutdown.install_daemon_default_executor()
        except Exception:
            pass

        # 启动时按配置自动清空过期回收站条目（默认 10 天）
        try:
            from src.core.recycle_bin import get_recycle_bin
            get_recycle_bin(self.db_manager).auto_purge_from_config()
        except Exception as e:
            logger.debug(f"回收站自动清空跳过: {e}")
        
        # 启动浏览器阅读器服务器
        try:
            from src.utils.browser_reader_server_manager import start_browser_reader_server
            success = start_browser_reader_server()
            if success:
                logger.info("浏览器阅读器服务器已自动启动")
            else:
                logger.warning("浏览器阅读器服务器启动失败")
        except Exception as e:
            logger.error(f"启动浏览器阅读器服务器时出错: {e}")

        # 注册所有主题到 Textual 并激活当前主题
        try:
            self.theme_manager.register_with_textual(self)
        except Exception as e:
            logger.debug(f"注册主题到 Textual 失败（可忽略）：{e}")

        # 通过全局观察者联动：appearance.theme 改变时，同步 UI 主题为同名并刷新
        try:
            from src.config.settings.setting_observer import global_observer_manager, SettingObserver
            
            # 创建适当的观察者类来包装方法
            class AppThemeObserver(SettingObserver):
                def __init__(self, app_instance):
                    self.app = app_instance
                
                def on_setting_changed(self, event):
                    """设置变更时的回调"""
                    from src.config.settings.setting_observer import SettingChangeEvent
                    if isinstance(event, SettingChangeEvent):
                        self.app._on_content_theme_changed(event.new_value)
            
            # 注册观察者
            if hasattr(self, "_on_content_theme_changed"):
                observer = AppThemeObserver(self)
                global_observer_manager.register_observer(observer, "appearance.theme")

            # 注册语言联动观察者：advanced.language 改变后，同步全局 i18n 并刷新界面
            class AppLanguageObserver(SettingObserver):
                def __init__(self, app_instance):
                    self.app = app_instance
                def on_setting_changed(self, event):
                    from src.config.settings.setting_observer import SettingChangeEvent
                    try:
                        if isinstance(event, SettingChangeEvent):
                            new_locale = getattr(event, "new_value", None)
                            if isinstance(new_locale, str) and new_locale:
                                # 同步全局语言
                                try:
                                    get_global_i18n().set_locale(new_locale)
                                except Exception:
                                    pass
                                # 刷新标题（基于新语言）
                                try:
                                    self.app._title = get_global_i18n().t("app.name")
                                    self.app._sub_title = get_global_i18n().t("app.description")
                                except Exception:
                                    pass
                                # 触发界面刷新（尽量 recompose）
                                try:
                                    try:
                                        self.app.refresh(layout=True)
                                    except Exception:
                                        self.app.refresh()
                                    if hasattr(self.app, "screen") and self.app.screen and hasattr(self.app.screen, "refresh"):
                                        self.app.screen.refresh(recompose=True)
                                    # 刷新其它已安装屏幕
                                    screens = []
                                    if hasattr(self.app, "installed_screens"):
                                        screens = list(getattr(self.app, "installed_screens").values())  # type: ignore[attr-defined]
                                    elif hasattr(self.app, "screens"):
                                        screens = list(getattr(self.app, "screens").values())  # type: ignore[attr-defined]
                                    for sc in screens:
                                        if sc is not self.app.screen and hasattr(sc, "refresh"):
                                            sc.refresh(recompose=True)
                                except Exception:
                                    pass
                    except Exception:
                        pass
            try:
                global_observer_manager.register_observer(AppLanguageObserver(self), "advanced.language")
            except Exception:
                pass
        except Exception as e:
            logger.debug(f"注册主题联动观察者失败（可忽略）：{e}")
        
        # 初始化默认加载动画组件
        self._initialize_loading_animation()

        # 启动内存监控器：根据配置的缓存大小选择阈值
        try:
            from src.utils.memory_monitor import MemoryMonitor
            from src.utils.cache_manager import release_memory
            cfg = self.config_manager.get_config()
            adv = cfg.get("advanced", {})
            cache_mb = int(adv.get("cache_size", 100))
            # 高水位线：缓存大小的 1.5 倍；收缩目标为缓存大小
            high_water = max(64, int(cache_mb * 1.5)) * 1024 * 1024
            target = max(32, int(cache_mb)) * 1024 * 1024

            def on_pressure():
                # 集中释放：收缩全部缓存（含 parsing_result_cache）并触发已注册钩子
                # （书籍正文 LRU 回收、渲染缓冲释放等）
                try:
                    release_memory("normal")
                except Exception:
                    pass
                try:
                    # 释放当前屏幕的渲染结果（若支持）；保留正文，避免界面空白
                    if hasattr(self, "screen") and self.screen:
                        rdr = getattr(self.screen, "content_renderer", None)
                        if rdr is not None:
                            if hasattr(rdr, "rendered_pages"):
                                rdr.rendered_pages = []
                            if hasattr(rdr, "pages"):
                                rdr.pages = []
                except Exception:
                    pass

            self._memory_monitor = MemoryMonitor(high_water, target, on_pressure)
            self._memory_monitor.start(interval_sec=2.0)
        except Exception as e:
            logger.debug(f"内存监控启动失败（可忽略）：{e}")

        # 启动静置自动一键爬取检测（仅统计 Python 端人为操作）
        try:
            from src.core.idle_auto_crawl_manager import get_idle_auto_crawl_manager
            get_idle_auto_crawl_manager(self).start()
        except Exception as e:
            logger.debug(f"静置自动爬取检测启动失败（可忽略）：{e}")

        # 启动静置自动批量去重检测（独立计时，后台执行、结果暂存）
        try:
            from src.core.idle_auto_dedup_manager import get_idle_auto_dedup_manager
            get_idle_auto_dedup_manager(self).start()
        except Exception as e:
            logger.debug(f"静置自动去重检测启动失败（可忽略）：{e}")

        # 若通过 CLI 指定了书籍文件，直接打开阅读器并跳过登录/欢迎流程
        try:
            if getattr(self, "book_file", None):
                self._open_book_file(self.book_file)
                return
        except Exception:
            pass

        # 伪用户系统：显示登录屏幕（优先于启动密码）
        try:
            from src.ui.screens.login_screen import LoginScreen
            from src.ui.screens.lock_screen import LockScreen
            from src.utils.multi_user_manager import multi_user_manager
            
            async def _wait_login_then_enter():
                # 检查多用户设置，如果禁用则检查启动密码
                if not multi_user_manager.should_show_login():
                    # 多用户功能禁用，检查启动密码模式
                    config = self.config_manager.get_config()
                    advanced_config = config.get("advanced", {})
                    password_enabled = advanced_config.get("password_enabled", False)
                    startup_password = advanced_config.get("password", "")
                    
                    # 如果启动密码模式开启，需要验证密码
                    if password_enabled and startup_password:
                        password_correct = await self.push_screen_wait(LockScreen(startup_password))
                        if not password_correct:
                            # 密码错误或取消，退出应用
                            self.exit()
                            return
                    
                    # 多用户功能禁用，直接返回超级管理员信息
                    super_admin_info = {
                        "id": 0,
                        "username": "super_admin",
                        "role": "super_admin",
                        "permissions": ["read", "write", "delete", "manage_users", "manage_books", "manage_settings"]
                    }
                    self.current_user = super_admin_info
                    try:
                        # 同步到书架过滤
                        self.bookshelf.set_current_user(super_admin_info.get("id"), super_admin_info.get("role", "super_admin"))
                    except Exception:
                        pass
                    # 直接进入欢迎页
                    self.push_screen("welcome")
                    return
                
                # 多用户启用，显示登录界面（此时启动密码模式自动关闭）
                user = await self.push_screen_wait(LoginScreen(self.theme_manager, self.db_manager))
                # user 为 None 则匿名，仍可进入但无权限
                if isinstance(user, dict):
                    self.current_user = user
                    try:
                        # 同步到书架过滤
                        self.bookshelf.set_current_user(user.get("id"), user.get("role", "user"))
                    except Exception:
                        pass
                # 登录后进入欢迎页
                self.push_screen("welcome")
            self.run_worker(_wait_login_then_enter(), exclusive=True)
            return
        except Exception as e:
            logger.debug(f"登录屏幕加载失败（可忽略）：{e}")
            # 若登录屏幕异常，回退到欢迎页
            self.push_screen("welcome")
            return

        # 如果指定了小说文件，直接打开阅读
        if self.book_file:
            self._open_book_file(self.book_file)
        else:
            # 显示欢迎屏幕（作为默认页面）
            self.push_screen("welcome")

        # 启动全局内存日志面板（非文件日志模式下自动显示）
        self._setup_mem_log_overlay()

    def on_unmount(self) -> None:
        """应用退出时停止静置检测器。"""
        try:
            from src.core.idle_auto_crawl_manager import stop_idle_auto_crawl_manager
            stop_idle_auto_crawl_manager(self)
        except Exception:
            pass
        try:
            from src.core.idle_auto_dedup_manager import stop_idle_auto_dedup_manager
            stop_idle_auto_dedup_manager(self)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 全局内存日志面板：非文件日志模式下自动显示处理进度/步骤
    # （挂载到当前活动屏幕上的浮动覆盖层，切屏时自动重建）
    # ------------------------------------------------------------------
    MEM_LOG_ID = "global-mem-log"

    def _setup_mem_log_overlay(self) -> None:
        """初始化全局内存日志面板：定时刷新，并立即确保覆盖层存在。"""
        try:
            self.set_interval(1.0, self._refresh_mem_log)
        except Exception:
            pass
        self._ensure_mem_log_overlay()
        self._refresh_mem_log()

    def _ensure_mem_log_overlay(self) -> None:
        """确保当前活动屏幕上存在内存日志覆盖层（文件日志模式下则移除）。"""
        try:
            from textual.widgets import RichLog
            # 文件日志模式下不显示内存面板
            if is_file_logging_enabled():
                try:
                    self.screen.query_one(f"#{self.MEM_LOG_ID}", RichLog).remove()
                except Exception:
                    pass
                return
            # 当前屏幕已存在则跳过
            try:
                self.screen.query_one(f"#{self.MEM_LOG_ID}", RichLog)
                return
            except Exception:
                pass
            widget = RichLog(id=self.MEM_LOG_ID, classes="mem-log-panel")
            self.screen.mount(widget)
            # 使其成为底部浮动覆盖层，不挤压原有布局
            try:
                widget.styles.position = "absolute"
                widget.styles.bottom = 0
                widget.styles.left = 0
                widget.styles.right = 0
                widget.styles.height = 12
                widget.styles.layer = "overlay"
                widget.styles.background = "black"
                widget.styles.border = ("round", "grey")
                layers = list(self.screen.styles.layers or ())
                if "overlay" not in layers:
                    layers.append("overlay")
                    self.screen.styles.layers = tuple(layers)
            except Exception:
                pass
        except Exception:
            pass

    def _refresh_mem_log(self) -> None:
        """刷新内存日志面板内容（仅在非文件日志模式且有覆盖层时）。"""
        try:
            from textual.widgets import RichLog
            if is_file_logging_enabled():
                return
            widget = self.screen.query_one(f"#{self.MEM_LOG_ID}", RichLog)
            widget.clear()
            for line in get_recent_memory_logs(200):
                widget.write(line)
        except Exception:
            pass
    
    def action_show_help(self) -> None:
        """显示帮助屏幕"""
        self.push_screen(HelpScreen())

    def action_open_recycle_bin(self) -> None:
        """H 键 - 全局打开回收站，任何界面均可唤起。"""
        from src.ui.dialogs.recycle_bin_dialog import RecycleBinDialog

        def on_close(result: Optional[Dict[str, Any]]) -> None:
            # 若回收站内做过恢复/清空，刷新书库内存状态
            if result and result.get("refresh") and getattr(self, "bookshelf", None):
                try:
                    self.bookshelf._load_books()
                except Exception:
                    pass

        self.push_screen(
            RecycleBinDialog(self.theme_manager, self.bookshelf), on_close
        )

    def action_show_operation_history(self) -> None:
        """O 键 - 全局打开操作历史，可撤销 / 重做任意批次。"""
        self.push_screen("operation_history")

    def action_show_task_center(self) -> None:
        """J 键 - 全局打开任务中心，统一查看 / 操作所有后台任务。"""
        self.push_screen("task_center")

    def action_view_logs(self) -> None:
        """L 键 - 全局打开日志查看器，任何界面均可唤起。"""
        from src.ui.utils.log_viewer_utils import open_log_viewer

        status = open_log_viewer(self)
        t = get_global_i18n().t
        if status in ("memory", "file"):
            self.notify(f"📋 {t('crawler.log_viewer_opened')}")
        elif status == "missing":
            self.notify("Log file not found", severity="warning")
        elif status == "error":
            self.notify(f"❌ {t('crawler.open_log_viewer_failed')}")
    
    def action_show_bookshelf(self) -> None:
        """显示书架屏幕（按权限）"""
        if self.has_permission("bookshelf.read"):
            self.push_screen(BookshelfScreen(self.theme_manager, self.bookshelf, self.statistics_manager, self.book_manager))
        else:
            try:
                self.notify(get_global_i18n().t("app.open_bookshelf"), severity="warning")
            except Exception:
                logger.info("无权限访问书架")
    
    def action_show_settings(self) -> None:
        """显示设置屏幕（按权限）"""
        if self.has_permission("settings.open"):
            self.push_screen("settings")
        else:
            try:
                self.notify(get_global_i18n().t("app.open_settings"), severity="warning")
            except Exception:
                logger.info("无权限打开设置")
    
    def action_show_statistics(self) -> None:
        """显示统计屏幕（按权限）"""
        if self.has_permission("statistics.open"):
            self.push_screen(StatisticsScreen(self.theme_manager, self.statistics_manager))
        else:
            try:
                self.notify(get_global_i18n().t("app.open_statistics"), severity="warning")
            except Exception:
                logger.info("无权限打开统计")

    def action_pick_theme(self) -> None:
        """在 worker 中打开主题选择器，选择后应用主题并同步设置（兼容旧版 Textual）"""
        try:
            themes = self.theme_manager.get_available_themes()
            if not themes:
                try:
                    self.notify(get_global_i18n().t("app.no_theme"), severity="warning")
                except Exception:
                    logger.info("没有可用主题")
                return

            async def _worker():
                try:
                    chosen = await self.push_screen_wait(ThemeSelectScreen(themes))
                    if not chosen:
                        return

                    def _apply():
                        # 使用通用运行时应用方法
                        self._apply_theme_runtime(chosen, notify=True)

                    # 在 UI 线程应用更改（使用通用调度，避免 call_from_thread 限制）
                    try:
                        if hasattr(self, "schedule_on_ui"):
                            self.schedule_on_ui(_apply)  # type: ignore[attr-defined]
                        elif hasattr(self, "call_after_refresh"):
                            self.call_after_refresh(_apply)  # type: ignore[attr-defined]
                        else:
                            _apply()
                    except Exception:
                        _apply()
                except Exception as e:
                    logger.error(f"主题选择失败: {e}")

            # 在 worker 中运行等待弹窗
            self.run_worker(_worker(), exclusive=True)
        except Exception as e:
            logger.error(f"主题选择失败: {e}")

    async def action_select_theme(self) -> None:
        """打开主题选择器，选择后应用主题并同步设置"""
        try:
            themes = self.theme_manager.get_available_themes()
            if not themes:
                try:
                    self.notify(get_global_i18n().t("app.no_theme"), severity="warning")
                except Exception:
                    logger.info("没有可用主题")
                return
            chosen = await self.push_screen_wait(ThemeSelectScreen(themes))
            if not chosen:
                return
            if self.theme_manager.set_theme(chosen):
                # 应用 Textual 原生主题
                try:
                    theme_obj = self.theme_manager.get_theme_object(chosen)
                    if theme_obj:
                        self.register_theme(theme_obj)
                except Exception:
                    pass
                self.theme = chosen
                try:
                    self.refresh(layout=True)
                except Exception:
                    pass
                try:
                    self.notify(f"{get_global_i18n().t('app.changed_theme')}：{chosen}", severity="information")
                except Exception:
                    logger.info(f"已切换主题：{chosen}")
        except Exception as e:
            logger.error(f"主题选择失败: {e}")
    
    def action_switch_theme(self) -> None:
        """覆盖内置 Switch Theme：调用自定义主题选择器"""
        try:
            self.action_pick_theme()
        except Exception as e:
            logger.error(f"切换主题失败: {e}")

    def switch_theme(self) -> None:
        """供 Ctrl-P 内置命令直接调用的同名方法，转到自定义主题选择器"""
        try:
            self.action_pick_theme()
        except Exception as e:
            logger.error(f"切换主题失败: {e}")

    def _apply_theme_runtime(self, name: str, notify: bool = False, preview: bool = False) -> None:
        """
        运行时应用主题到 App（基于 Textual 原生 Theme 系统）。
        preview=True 时仅做轻量预览刷新。
        """
        try:
            if not name:
                return
            if not self.theme_manager.set_theme(name):
                return
            # Textual 原生主题应用：设置 app.theme 即可
            try:
                try:
                    self.register_theme(self.theme_manager.get_theme_object(name))
                except Exception:
                    pass
                self.theme = name
            except Exception as e:
                logger.debug(f"应用 Textual 原生主题失败: {e}")

            if preview:
                try:
                    self.refresh()
                except Exception:
                    pass
            else:
                # 完整刷新
                try:
                    self.refresh(layout=True)
                except Exception:
                    try:
                        self.refresh()
                    except Exception:
                        pass
                # 刷新所有已安装屏幕
                try:
                    screens = []
                    if hasattr(self, "installed_screens"):
                        screens = list(self.installed_screens.values())
                    elif hasattr(self, "screens"):
                        screens = list(self.screens.values())
                    for sc in screens:
                        try:
                            if hasattr(sc, "refresh"):
                                sc.refresh(recompose=True)
                        except Exception:
                            pass
                except Exception:
                    pass

                if notify:
                    try:
                        self.notify(f"{get_global_i18n().t('app.changed_theme')}：{name}", severity="information")
                    except Exception:
                        logger.info(f"已切换主题：{name}")
        except Exception as _e:
            logger.debug(f"_apply_theme_runtime 失败（可忽略）：{_e}")
    
    def _initialize_loading_animation(self) -> None:
        """初始化加载动画组件"""
        try:
            from src.ui.components.loading_animation import SpinnerAnimation
            
            # 确保动画管理器已初始化
            if not hasattr(self, 'animation_manager') or self.animation_manager is None:
                from src.ui.components.loading_animation import AnimationManager
                self.animation_manager = AnimationManager()
            
            # 设置默认动画实例
            self.animation_manager.set_default_animation(SpinnerAnimation({}))
            
            logger.debug(get_global_i18n().t("common.default_animation_inited"))
            
        except ImportError as e:
            logger.warning(get_global_i18n().t("common.load_animation_failed", error=str(e)))
        except Exception as e:
            logger.error(get_global_i18n().t("common.init_animation_error", error=str(e)))
    
    async def action_back(self) -> None:
        """
        统一 ESC 行为：
        - 欢迎页：退出应用
        - 其他页面/对话框：返回上一层
        """
        try:
            # 若当前是欢迎页，退出
            from src.ui.screens.welcome_screen import WelcomeScreen as _WS
            if isinstance(self.screen, _WS):
                await self.action_quit() if hasattr(self, "action_quit") else self.exit()
                return
            # 非欢迎页：返回上一层
            # 优先关闭模态或子屏幕
            if hasattr(self, "pop_screen"):
                self.pop_screen()
        except Exception:
            # 兜底：如果没有可返回的页面，不执行退出
            pass

    def action_boss_key(self) -> None:
        """激活老板键"""
        self.push_screen(BossKeyScreen(self.theme_manager))

    def action_toggle_focus(self) -> None:
        """
        Ctrl+A：最大化 / 还原「当前光标所在控件」（Textual 原生专注模式，全局可用）。

        依赖 Screen.maximize/minimize：把当前聚焦控件占满全屏、自动隐藏其它控件，
        再次按 Ctrl+A 或 Esc 即可还原。
        """
        focused = self.focused
        if focused is None:
            return
        if self.screen.maximized is not None:
            self.screen.minimize()
        else:
            self.screen.maximize(focused)

    async def action_toggle_view(self) -> None:
        """
        全局 ``V``：在「当前光标所在（或首个可见）表格」与「看板视图」之间切换。

        实现方式：保留原 ``DataTable`` 完全不动，仅是隐藏它并挂载一个只读的
        ``BoardView`` 镜像组件；再次按下则卸载看板、恢复表格。因此 144+ 处
        ``query_one("#id", DataTable)``、相关事件与方法调用均不受影响。
        """
        screen = self.screen
        focused = self.focused

        # 1) 若当前已处于看板模式：优先取「焦点所在（或其祖先链上）的看板」，
        #    从中拿回它镜像的源表并切回。注意：源表此时 display=none，不能
        #    再用「找可见表格」的逻辑，否则会漏判导致切不回去。
        board: Optional[BoardView] = None
        if focused is not None:
            node = focused
            while node is not None:
                if isinstance(node, BoardView):
                    board = node
                    break
                node = node.parent
        if board is None:
            board = next(iter(screen.query(BoardView)), None)
        if board is not None:
            table = board.source
            board.remove()
            table.styles.display = "block"
            table.focus()
            return

        # 2) 否则处于表格模式，找要切换的表格：优先光标所在（含祖先链）的表
        table: Optional[DataTable] = None
        node = focused
        while node is not None:
            if isinstance(node, DataTable):
                table = node
                break
            node = node.parent

        # 3) 否则取当前屏幕上首个可见（非看板模式）的表格
        if table is None:
            for dt in screen.query(DataTable):
                if dt.styles.display != "none":
                    table = dt
                    break

        if table is None or table.id is None:
            return

        board_id = BoardView.board_id_for(table)
        existing = next(iter(screen.query(f"#{board_id}")), None)
        if existing is not None:
            # 切回表格模式（兜底分支，正常不会走到这里）
            existing.remove()
            table.styles.display = "block"
            table.focus()
        else:
            # 切入看板模式
            table.styles.display = "none"
            # 若当前屏幕支持分页（有翻页 action），把翻页方法传给看板，
            # 使方向键在页边界能自动翻页并对焦到新页首/末张。
            on_reach_next = getattr(screen, "action_next_page", None)
            on_reach_prev = getattr(screen, "action_prev_page", None)
            board = BoardView(
                source=table,
                id=board_id,
                on_reach_next=on_reach_next,
                on_reach_prev=on_reach_prev,
            )
            await table.parent.mount(board, before=table)
            board.focus()

    def _open_book_file(self, book_file: str) -> None:
        """
        直接打开指定的书籍文件
        
        Args:
            book_file: 书籍文件路径
        """
        try:
            # 创建临时的Book对象
            from src.core.book import Book
            import os
            
            # 从文件路径提取书籍信息
            file_name = os.path.basename(book_file)
            book_name = os.path.splitext(file_name)[0]
            
            # 创建Book对象并加载内容
            book = Book(book_file, book_name, get_global_i18n().t("common.unknown_author"))
            
            # 检查是否为PDF文件，如果是加密PDF需要处理密码
            if book_file.lower().endswith('.pdf'):
                # 检查PDF是否需要密码
                from src.parsers.pdf_encrypt_parser import PdfEncryptParser
                pdf_parser = PdfEncryptParser(app=self)
                if pdf_parser.is_encrypted_pdf(book_file):
                    # 优先使用启动前通过 CLI 获取的密码，避免在 UI 运行期进行命令行输入
                    password = getattr(self, "cli_password", None)
                    if password:
                        book = Book(book_file, book_name, get_global_i18n().t("common.unknown_author"), password=password)
            
            # 加载书籍内容
            content = book.get_content()

            # 加载后再尝试补全作者，避免在加密且无密码时触发密码弹窗
            try:
                if hasattr(self, "bookshelf") and self.bookshelf:
                    # 仅当已提供密码或文件非加密时再尝试作者补全
                    do_update = True
                    try:
                        if book.file_name.lower().endswith('.pdf'):
                            # 若是PDF且没有密码，跳过作者补全以避免触发密码请求
                            if not getattr(book, "password", None):
                                do_update = False
                    except Exception:
                        pass
                    if do_update:
                        self.bookshelf.maybe_update_author(book)
            except Exception:
                pass
            
            if not content:
                self.notify(f"{get_global_i18n().t("app.load_content_failed")}: {book_file}", severity="error")
                self.push_screen("bookshelf")
                return
            
            # 打开终端阅读器屏幕（使用新的现代化架构）
            self.push_screen(ReaderScreen(book, self.theme_manager, self.statistics_manager, self.bookmark_manager, self.bookshelf))
            
        except Exception as e:
            self.notify(f"{get_global_i18n().t("common.open_book_failed")}: {e}", severity="error")
            # 失败时回退到书架界面
            self.push_screen("bookshelf")
    
    def _get_cli_password(self, file_path: str) -> Optional[str]:
        """
        CLI模式下获取PDF密码
        
        Args:
            file_path: PDF文件路径
            
        Returns:
            密码字符串，如果用户取消则为None
        """
        try:
            print(f"\n{get_global_i18n().t('app.pdf_need_password')}: {os.path.basename(file_path)}")
            # 使用标准输入避免在 Textual 环境下阻塞
            print(get_global_i18n().t('app.password_info'), end="", flush=True)
            password = input().strip()
            if password.lower() == 'cancel':
                return None
            return password
        except Exception as e:
            logger.error(f"CLI密码输入失败: {e}")
            return None
    
    def open_book(self, book_id: str) -> None:
        """
        打开书籍
        
        Args:
            book_id: 书籍ID
        """
        book = self.bookshelf.get_book(book_id)
        if book:
            # 在打开前尝试补全作者（静默忽略失败）
            try:
                if hasattr(self, "bookshelf") and self.bookshelf:
                    self.bookshelf.maybe_update_author(book)
            except Exception:
                pass
            # 使用新的终端阅读器屏幕
            self.push_screen(ReaderScreen(book, self.theme_manager, self.statistics_manager, self.bookmark_manager, self.bookshelf))
        else:
            self.notify(get_global_i18n().t("error.book_not_found"), severity="error")
    
    @on(RequestPasswordMessage)
    async def handle_request_password(self, message: RequestPasswordMessage) -> None:
        """
        主线程处理解析线程发来的密码输入请求（装饰器版本）
        """
        try:
            try:
                if hasattr(self, "animation_manager") and getattr(self, "animation_manager"):
                    self.animation_manager.hide_default()
            except Exception:
                pass
            from src.ui.dialogs.password_dialog import PasswordDialog
            self.logger.info(f"App.handle_request_password: showing dialog for {message.file_path}")
            # 若已有弹窗激活，则仅登记等待者，避免重复弹窗
            if getattr(self, "_modal_active", False):
                try:
                    self._password_waiters.append(message.future)
                except Exception:
                    pass
                return
            # 打开弹窗，标记模态激活以抑制加载动画
            self._modal_active = True
            # 将当前请求加入等待队列
            try:
                self._password_waiters.append(message.future)
            except Exception:
                pass
            def _on_result(result):
                # 弹窗结束，取消模态标记，并回填所有等待者
                self._modal_active = False
                try:
                    waiters = list(getattr(self, "_password_waiters", []))
                    self._password_waiters = []
                except Exception:
                    waiters = [message.future]
                for fut in waiters:
                    try:
                        import asyncio as __aio
                        if isinstance(fut, __aio.Future):
                            loop = getattr(fut, "_loop", None) or getattr(self, "_main_loop", None)
                            if loop and hasattr(loop, "call_soon_threadsafe"):
                                loop.call_soon_threadsafe(lambda f=fut, r=result: (not f.done()) and f.set_result(r))
                            else:
                                if not fut.done():
                                    fut.set_result(result)
                        else:
                            if hasattr(fut, "done") and hasattr(fut, "set_result") and not fut.done():
                                fut.set_result(result)
                    except Exception:
                        pass
            PasswordDialog.show(self, message.file_path, callback=_on_result)
        except Exception as e:
            self.logger.error(f"App.handle_request_password failed: {e}")
            if not message.future.done():
                message.future.set_result(None)

    # 兼容模式：不依赖装饰器的传统命名处理函数
    def on_request_password(self, message: RequestPasswordMessage) -> None:
        """
        兼容旧版本 Textual 的消息处理函数：创建协程处理请求
        """
        async def _do():
            try:
                try:
                    if hasattr(self, "animation_manager") and getattr(self, "animation_manager"):
                        self.animation_manager.hide_default()
                except Exception:
                    pass
                from src.ui.dialogs.password_dialog import PasswordDialog
                self.logger.info(f"App.on_request_password: showing dialog for {message.file_path}")
                # 若已有弹窗激活，则仅登记等待者，避免重复弹窗
                if getattr(self, "_modal_active", False):
                    try:
                        self._password_waiters.append(message.future)
                    except Exception:
                        pass
                    return
                # 打开弹窗，标记模态激活以抑制加载动画
                self._modal_active = True
                # 将当前请求加入等待队列
                try:
                    self._password_waiters.append(message.future)
                except Exception:
                    pass
                def _on_result(result):
                    # 弹窗结束，取消模态标记，并回填所有等待者
                    self._modal_active = False
                    try:
                        waiters = list(getattr(self, "_password_waiters", []))
                        self._password_waiters = []
                    except Exception:
                        waiters = [message.future]
                    for fut in waiters:
                        try:
                            import asyncio as __aio
                            if isinstance(fut, __aio.Future):
                                loop = getattr(fut, "_loop", None) or getattr(self, "_main_loop", None)
                                if loop and hasattr(loop, "call_soon_threadsafe"):
                                    loop.call_soon_threadsafe(lambda f=fut, r=result: (not f.done()) and f.set_result(r))
                                else:
                                    if not fut.done():
                                        fut.set_result(result)
                            else:
                                if hasattr(fut, "done") and hasattr(fut, "set_result") and not fut.done():
                                    fut.set_result(result)
                        except Exception:
                            pass
                PasswordDialog.show(self, message.file_path, callback=_on_result)
            except Exception as e:
                self.logger.error(f"App.on_request_password failed: {e}")
                if not message.future.done():
                    message.future.set_result(None)
        try:
            asyncio.create_task(_do())
        except Exception as e:
            # 极端兜底：同步失败时直接回写 None，避免解析侧挂起
            self.logger.error(f"App.on_request_password scheduling failed: {e}")
            if not message.future.done():
                message.future.set_result(None)

    # 兜底总线：拦截所有消息，手动路由 RequestPasswordMessage
    def on_message(self, message: Message) -> None:
        try:
            # 仅处理刷新内容消息；RequestPasswordMessage 已由 @on 装饰器处理
            if isinstance(message, RefreshContentMessage):
                self.logger.info("App.on_message(RefreshContentMessage): routing refresh content message")
                if hasattr(self, 'screen') and self.screen:
                    self.screen.post_message(message)
        except Exception as e:
            self.logger.error(f"App.on_message routing failed: {e}")

    # 直接供解析线程调用的主线程桥接方法（通过 call_from_thread 调度）
    def request_password_async(self, file_path: str, max_attempts: int, future) -> None:
        """
        在 UI 线程直接 push_screen 打开密码弹窗，通过回调设置 future。
        不使用 run_worker/协程，避免在 Textual 6.3.0 下触发事件循环阻塞。
        """
        self.logger.info(f"App.request_password_async: entered for {file_path}")

        def _set_future_result(val):
            try:
                import asyncio as __aio
                if isinstance(future, __aio.Future):
                    loop = getattr(future, "_loop", None) or getattr(self, "_main_loop", None)
                    if loop and hasattr(loop, "call_soon_threadsafe"):
                        loop.call_soon_threadsafe(lambda: (not future.done()) and future.set_result(val))
                    else:
                        if not future.done():
                            future.set_result(val)
                else:
                    if hasattr(future, "done") and hasattr(future, "set_result") and not future.done():
                        future.set_result(val)
            except Exception:
                try:
                    if hasattr(future, "done") and hasattr(future, "set_result") and not future.done():
                        future.set_result(None)
                except Exception:
                    pass

        try:
            # 抑制默认动画，避免覆盖输入
            try:
                if hasattr(self, "animation_manager") and getattr(self, "animation_manager"):
                    self.animation_manager.hide_default()
            except Exception:
                pass

            from src.ui.dialogs.password_dialog import PasswordDialog
            self.logger.info(f"App.request_password_async: showing dialog for {file_path}")

            # 已有模态激活则进入队列，避免重复弹窗
            if getattr(self, "_modal_active", False):
                try:
                    self._password_waiters.append(future)
                except Exception:
                    pass
                return

            # 标记模态激活并登记等待者
            self._modal_active = True
            try:
                self._password_waiters.append(future)
            except Exception:
                pass

            def _on_result(result):
                # 弹窗结束，取消模态标记，并将结果分发给所有等待者
                self._modal_active = False
                try:
                    waiters = list(getattr(self, "_password_waiters", []))
                    self._password_waiters = []
                except Exception:
                    waiters = [future]
                for fut in waiters:
                    try:
                        if hasattr(fut, "done") and hasattr(fut, "set_result") and not fut.done():
                            _set_future_result(result if result is not None else None)
                    except Exception:
                        pass

            # 直接在 UI 线程推屏。调用方确保通过 schedule_on_ui/call_from_thread 投递到 UI 线程。
            PasswordDialog.show(self, file_path, callback=_on_result)
        except Exception as e:
            self.logger.error(f"App.request_password_async failed: {e}")
            _set_future_result(None)

    def on_screen_resume(self, screen: Screen[None]) -> None:
        """
        屏幕恢复时的回调
        
        Args:
            screen: 屏幕对象
        """
        # 更新标题
        if hasattr(screen, "TITLE"):
            self._sub_title = screen.TITLE

        # 全局内存日志面板：恢复时在非文件模式下确保显示（模态弹窗不挂载）
        try:
            if not isinstance(screen, ModalScreen):
                self._ensure_mem_log_overlay()
                self._refresh_mem_log()
        except Exception:
            pass

    def _on_content_theme_changed(self, name: str) -> None:
        """
        当设置中心的主题名称变化时，联动应用 UI 主题到同名主题，并刷新全局。
        """
        try:
            if not name:
                return
            if self.theme_manager.set_theme(name):
                # 通过 Textual 原生系统应用主题
                try:
                    theme_obj = self.theme_manager.get_theme_object(name)
                    if theme_obj:
                        self.register_theme(theme_obj)
                except Exception:
                    pass
                try:
                    self.theme = name
                except Exception:
                    pass
                # 持久化到 appearance.theme（由 ConfigAdapter 统一管理）
                try:
                    self.settings_registry.set_value("appearance.theme", name)
                except Exception:
                    pass
                # 全局刷新
                try:
                    self.refresh(layout=True)
                except Exception:
                    try:
                        self.refresh()
                    except Exception:
                        pass
        except Exception as e:
            logger.debug(f"联动应用 UI 主题失败（可忽略）：{e}")

    # 显式声明 schedule_on_ui 实例方法，委托到通用函数，消除类型检查告警
    def schedule_on_ui(self, fn) -> None:
        try:
            # 调用模块级封装
            from src.ui.app import schedule_on_ui as _schedule_on_ui
            _schedule_on_ui(self, fn)
        except Exception as ex:
            try:
                fn()
            except Exception:
                logger.debug(f"schedule_on_ui delegate failed: {ex}")

    def _force_theme_refresh(self) -> None:
        """
        深度强制刷新主题：
        - reload_css（若支持）
        - App 布局刷新
        - 当前屏幕与其他屏幕 recompose 刷新
        - 对当前屏幕所有子组件递归 refresh(recompose=True)
        """
        # 1) 强制重载 CSS（若可用）
        try:
            if hasattr(self, "reload_css") and callable(getattr(self, "reload_css")):
                self.reload_css()  # type: ignore[attr-defined]
        except Exception:
            pass

        # 2) App 刷新布局
        try:
            try:
                self.refresh(layout=True)
            except Exception:
                self.refresh()
        except Exception:
            pass

        # 3) 收集屏幕列表
        screens = []
        try:
            if hasattr(self, "installed_screens"):
                screens = list(getattr(self, "installed_screens").values())  # type: ignore[attr-defined]
            elif hasattr(self, "screens"):
                screens = list(getattr(self, "screens").values())  # type: ignore[attr-defined]
        except Exception:
            screens = []

        # 4) 当前屏幕优先深度刷新
        try:
            current = getattr(self, "screen", None)
            if current:
                try:
                    # recompose 当前屏幕
                    if hasattr(current, "refresh"):
                        current.refresh(recompose=True)
                except Exception:
                    pass
                # 遍历所有子部件递归 recompose
                try:
                    # 优先使用 query("*")
                    if hasattr(current, "query"):
                        for w in list(current.query("*")):
                            try:
                                if hasattr(w, "refresh"):
                                    w.refresh(recompose=True)
                            except Exception:
                                pass
                    else:
                        # 兜底：尝试 children 属性
                        children = getattr(current, "children", None)
                        if children:
                            for w in list(children):
                                try:
                                    if hasattr(w, "refresh"):
                                        w.refresh(recompose=True)
                                except Exception:
                                    pass
                except Exception:
                    pass
        except Exception:
            pass

        # 5) 其他屏幕 recompose
        try:
            for sc in screens:
                if sc is not getattr(self, "screen", None):
                    try:
                        if hasattr(sc, "refresh"):
                            sc.refresh(recompose=True)
                    except Exception:
                        pass
        except Exception:
            pass

# 全局应用实例引用
_app_instance = None

def get_app_instance() -> Optional[NewReaderApp]:
    """
    获取全局应用实例
    
    Returns:
        Optional[NewReaderApp]: 应用实例，如果未初始化则为None
    """
    return _app_instance

# 在应用启动时设置全局实例
def on_app_start(app: NewReaderApp) -> None:
    """应用启动时的回调，设置全局实例"""
    global _app_instance
    _app_instance = app

# 在应用退出时清除全局实例
def on_app_exit(app: NewReaderApp) -> None:
    """应用退出时的回调，清除全局实例"""
    global _app_instance
    _app_instance = None
    try:
        if hasattr(app, "_memory_monitor") and getattr(app, "_memory_monitor"):
            app._memory_monitor.stop()
    except Exception:
        pass
    
    # 停止浏览器阅读器服务器
    try:
        from src.utils.browser_reader_server_manager import stop_browser_reader_server
        stop_browser_reader_server()
        logger.info("浏览器阅读器服务器已停止")
    except Exception as e:
        logger.error(f"停止浏览器阅读器服务器时出错: {e}")

# 伪用户系统：权限检查
def _has_permission(app_self: NewReaderApp, perm_key: str) -> bool:
    try:
        # 检查多用户设置，如果禁用则自动授予所有权限
        from src.utils.multi_user_manager import multi_user_manager
        if multi_user_manager.is_super_admin_mode():
            return True
            
        user = getattr(app_self, "current_user", None)
        if not user:
            return False
        role = user.get("role")
        uid = int(user.get("id"))
        return app_self.db_manager.has_permission(uid, perm_key, role=role)
    except Exception:
        return False

setattr(NewReaderApp, "has_permission", lambda self, k: _has_permission(self, k))

# 设置应用生命周期回调（Textual使用不同的生命周期方法名）
# 这些回调函数会在应用启动和退出时自动调用

# 提供一个通用的主线程调度方法，供解析线程调用
def schedule_on_ui(self: NewReaderApp, fn) -> None:
    """
    将回调安全地调度到 UI 主线程执行：
    - 仅使用 main_loop.call_soon_threadsafe 和 call_after_refresh/call_from_thread
    - 移除 threading.Timer 与直接调用，避免无事件循环环境导致错误
    - 使用一次性包装防止重复执行
    """
    executed = {"done": False}
    def do_once(tag: str):
        if executed["done"]:
            return
        executed["done"] = True
        try:
            logger.info(f"schedule_on_ui executing via {tag}")
            fn()
        except Exception as ex:
            logger.error(f"schedule_on_ui do_once({tag}) failed: {ex}")

    posted = False
    # 优先：asyncio 主循环
    try:
        if hasattr(self, "_main_loop") and self._main_loop:
            logger.info("schedule_on_ui posting via main_loop.call_soon_threadsafe")
            self._main_loop.call_soon_threadsafe(lambda: do_once("main_loop"))
            posted = True
    except Exception as e:
        logger.error(f"schedule_on_ui via main_loop failed: {e}")

    # 次优：Textual 的 call_from_thread（要求当前不在 UI 线程）
    if not posted:
        try:
            if hasattr(self, "call_from_thread"):
                logger.info("schedule_on_ui posting via call_from_thread")
                self.call_from_thread(lambda: do_once("call_from_thread"))
                posted = True
        except Exception as e2:
            logger.error(f"schedule_on_ui via call_from_thread failed: {e2}")

    # 兜底：下一帧执行
    if not posted:
        try:
            if hasattr(self, "call_after_refresh"):
                logger.info("schedule_on_ui posting via call_after_refresh")
                self.call_after_refresh(lambda: do_once("call_after_refresh"))  # type: ignore[attr-defined]
                posted = True
        except Exception as e4:
            logger.error(f"schedule_on_ui via call_after_refresh failed: {e4}")

    # 若仍未投递成功，则记录但不直接跨线程执行，避免无 loop 环境
    if not posted:
        logger.error("schedule_on_ui could not post to UI loop; callback dropped to avoid unsafe direct call")

# 将方法绑定到类（避免大范围修改）
setattr(NewReaderApp, "schedule_on_ui", schedule_on_ui)