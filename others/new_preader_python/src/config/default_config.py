"""
默认配置文件，包含应用程序的默认设置
"""

DEFAULT_CONFIG = {
    # 路径设置
    "paths": {
        "config_dir": "~/.config/new_preader",
        "database": "~/.config/new_preader/database.sqlite",
        "config_file": "~/.config/new_preader/config.json",
        "library": "~/Documents/NewReader/books"
    },
    
    # 外观设置
    "appearance": {
        "theme": "dark",  # 默认主题
        "border_style": "rounded",  # 边框样式: rounded, single, double, minimal
        "show_icons": True,  # 是否显示图标
        "animation_enabled": True,  # 是否启用动画
        "progress_bar_style": "bar",  # 进度条样式: bar, percentage, both
    },
    
    # 阅读设置
    "reading": {
        "font_size": 16,  # 字体大小
        "line_spacing": 1.2,  # 行间距
        "paragraph_spacing": 1.0,  # 段落间距
        "auto_page_turn_interval": 30,  # 自动翻页间隔(秒)
        "remember_position": True,  # 记住阅读位置
        "highlight_search": True,  # 高亮搜索结果
        "margin_left": 2,  # 左边距
        "margin_right": 2,  # 右边距
    },
    
    # 音频设置
    "audio": {
        "tts_enabled": True,  # 是否启用文本朗读
        "tts_speed": 150,  # 朗读速度 (words per minute)
        "tts_voice": "default",  # 朗读声音
        "tts_volume": 1.0,  # 朗读音量 (0.0-1.0)
    },
    
    # 高级设置
    "advanced": {
        "cache_size": 100,  # 缓存大小(MB)
        "language": "zh_CN",  # 界面语言
        "book_directories": [],  # 书籍目录列表
        "statistics_enabled": True,  # 是否启用阅读统计
        "backup_enabled": True,  # 是否启用备份
        "backup_interval": 7,  # 备份间隔(天)
        "debug_mode": True,  # 调试模式
        "multi_user_enabled": False,  # 是否启用多用户
        "password_enabled": False,  # 是否启用启动密码
        "password": "",  # 启动密码（明文存储）
        "auto_vacuum_enabled": True,  # 是否启用数据库自动清理
        "recycle_bin_auto_clear_days": 10,  # 回收站自动清空周期（天），0 表示永不自动清空
        "crawl_format_enabled": True,  # 爬取书籍格式化重排总开关；与各书籍网站开关同时开启才生效
    },

    # 书库目录监听 / 自动导入（N5 / P5.16）
    "library": {
        "watch_folders": [],          # 监听目录列表；为空时不启动监听
        "watch_enabled": False,       # 总开关，避免误监听
        "watch_poll_interval": 5.0,  # watchdog 不可用时的轮询间隔（秒）
    },

    # 爬取任务并发设置（N3 / P3.8）
    "crawler": {
        "global_concurrency": 4,  # 全局同时执行的爬取任务上限（TaskService.global_limit）
        "proxy_test_url": "https://www.baidu.com",  # 代理连通性探测地址（P3.11，后台 worker 使用）
        "retry_base_seconds": 300,  # 指数退避基数（秒）：第 n 次失败等待 base * 2^(n-1)
        "retry_max_attempts": 3,  # 连续失败上限，达到后不再自动重试（force=True 可绕过）
        "retry_cap_seconds": 86400,  # 单次退避上限（秒）
    },
    
    # 翻译设置
    "translation": {
        "translation_services": {
            "baidu": {
                "enabled": False,
                "app_id": "",
                "app_key": "",
                "api_url": "https://fanyi-api.baidu.com/api/trans/vip/translate"
            },
            "youdao": {
                "enabled": False,
                "app_key": "",
                "app_secret": "",
                "api_url": "https://openapi.youdao.com/api"
            },
            "google": {
                "enabled": False,
                "api_key": "",
                "api_url": "https://translation.googleapis.com/language/translate/v2"
            },
            "microsoft": {
                "enabled": False,
                "subscription_key": "",
                "region": "global",
                "api_url": "https://api.cognitive.microsofttranslator.com/translate"
            }
        },
        "default_service": "baidu",
        "source_language": "auto",
        "target_language": "zh",
        "cache_enabled": True,
        "cache_duration": 3600,  # 1小时
        "timeout": 10,
        "retry_count": 3
    },
    
    # 浏览器设置
    "browser": {
        "default_browser": "chrome",  # 默认浏览器: chrome, safari, brave
        "chrome_path": "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "safari_path": "/Applications/Safari.app/Contents/MacOS/Safari",
        "brave_path": "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
        "start_page": "last_book",  # 浏览器阅读器起始页: last_book(最后一次阅读书籍), welcome(欢迎页)
        "monitor_no_id_timeout": 10,  # 监听浏览器获取书籍ID时，若超过该秒数仍未获取到ID则自动停止监听（0表示不自动停止）
    },
    
    # 静置设置
    "idle": {
        "auto_one_click_crawl_enabled": False,  # 系统静置达到随机间隔后是否自动执行一键爬取
        "auto_one_click_crawl_interval_min": 1800,  # 静置自动一键爬取随机间隔下限（秒）
        "auto_one_click_crawl_interval_max": 3600,  # 静置自动一键爬取随机间隔上限（秒）
        "auto_dedup_enabled": False,  # 系统静置达到间隔后是否自动执行批量去重（后台、无弹窗、结果暂存）
        "auto_dedup_interval_minutes": 30,  # 静置自动批量去重间隔（分钟）
        "auto_dedup_timeout_minutes": 0,  # 静置自动去重最长执行时间（0=不限时，跑完为止，与手动去重结果一致）
        "auto_dedup_cooldown_days": 5,  # 自动去重冷却期（天）：上次完成后 X 天内不重复执行，0=不限制
    },

    # 去重检测阈值（P4.19：默认值与 V3 外置前硬编码值逐值一致，改配置才改变行为）
    "dedup": {
        "hash_threshold": 0.32,  # 指纹哈希切片匹配的基础判定阈值（原 _check_subset_relation_enhanced 的 0.32）
        "simhash_max_distance": 3,  # SimHash 允许的最大汉明距离（原 SIMHASH_THRESHOLD=3）
        "deep_similarity_threshold": 0.55,  # 深度内容规则A最低相似度（原 MIN_CONTENT_SIMILARITY=0.55）
        "title_similarity_threshold": 0.50,  # 文件名/标题兜底最低证据分（原 Level 3 的 0.50）
    },

    # 快捷键设置
    "keybindings": {
        # 阅读操作
        "prev_page": ["left", "h"],
        "next_page": ["right", "l"],
        "scroll_up": ["up", "k"],
        "scroll_down": ["down", "j"],
        "goto_page": ["g"],
        "toggle_auto_page": ["space"],
        "bookmark": ["b"],
        "bookmark_list": ["B"],
        "search": ["s"],
        "toggle_tts": ["r"],
        
        # 界面设置
        "toggle_theme": ["t"],
        "change_language": ["alt+l"],
        "open_settings": ["S"],
        "toggle_fullscreen": ["f"],
        "show_help": ["h"],
        "quit": ["q", "ctrl+c"],
        
        # 书架管理
        "open_bookshelf": ["k"],
        "add_book": ["a"],
        "add_book_directory": ["d"],
        "batch_operations": ["l"],
        "export_data": ["E"],
        "view_statistics": ["c"],
        "view_global_statistics": ["C"],
        
        # 高级功能
        "boss_key": ["/"],
        "reset_progress": ["R"],
        "adjust_font_size": ["F"],
        "adjust_line_spacing": ["L"],
        "adjust_paragraph_spacing": ["P"],
    },
    
    # 浏览器服务器设置
    "browser_server": {
        "host": "localhost",  # 服务器主机地址(支持任意地址)
        "port": 54321,  # 服务器端口(0表示随机分配)
        "port_range_min": 10000,  # 随机端口范围最小值
        "port_range_max": 60000,  # 随机端口范围最大值
        "max_retry_attempts": 10,  # 端口冲突时最大重试次数
        "lock_enabled": False,  # 浏览器阅读器锁屏开关（开启后每次打开需先设置密码锁屏）
        "startup_password_enabled": False,  # 浏览器阅读器开屏密码开关（开启后打开离线版/局域网版阅读器需先验证开屏密码）
        "startup_password": "",  # 浏览器阅读器开屏密码（在设置中心设置；明文保存，便于忘记后修改）
        "api_enabled": True,  # 是否提供后端数据接口（/api/* 已并入统一服务，与进度接口同端口）
        "api_port": 54322,  # 已废弃：/api/* 数据接口现统一使用上方 port；仅作旧配置兼容保留
        "api_base_url": "",  # 浏览器阅读器连接的后端接口地址，留空则使用本机统一服务地址（port）
        "api_secret": "",  # 后端数据接口密钥：浏览器阅读器须使用相同密钥才能通信，留空则为开放模式
        "lan_enabled": False,  # 局域网访问：开启后服务绑定 0.0.0.0，手机/平板可通过局域网 IP 打开书库与阅读页
        "trusted_origins": [],  # P6.1：可信 Origin 白名单（完整 http(s)://host[:port]），空列表表示仅本机/回环/LAN
        "allow_file_origin": True,  # P6.1：允许 file:// 阅读页（Origin: null）继续访问本地服务
        "enforce_host_whitelist": True,  # P6.1：校验 Host 头，拒绝非白名单主机
    },

    # HTML 手机模拟器设置（以移动端 UA 代理浏览网页）
    "mobile_simulator": {
        "host": "127.0.0.1",  # 仅监听本机，避免代理被外部利用
        "port": 54323,  # 首选端口；被占用时自动顺延，仍失败则由系统分配
        "start_url": "https://www.baidu.com",  # 点击「手机模拟器」按钮时默认打开的网址
        "device": "iphone",  # 默认设备预设：iphone / android / wechat / ipad / desktop
                             # 站点「爬取头 = 手机」时也使用这里选的移动端 UA（desktop 会被忽略）
        "verify_ssl": False,  # 部分书籍站点证书异常，默认不校验
    }
}
def get_available_themes():
    """
    动态获取所有可用的主题列表
    
    Returns:
        List[str]: 可用主题名称列表
    """
    import os
    import json
    
    themes_dir = os.path.join(os.path.dirname(__file__), "..", "themes", "data")
    available_themes = []
    
    if os.path.exists(themes_dir):
        for filename in os.listdir(themes_dir):
            if filename.endswith('.theme'):
                theme_path = os.path.join(themes_dir, filename)
                try:
                    with open(theme_path, 'r', encoding='utf-8') as f:
                        theme_data = json.load(f)
                        theme_name = theme_data.get('name')
                        if theme_name:
                            available_themes.append(theme_name)
                except Exception:
                    continue
    
    # 确保至少有基本主题
    if not available_themes:
        available_themes = ["dark", "light"]
    
    return sorted(available_themes)

# 支持的主题列表（动态获取）
AVAILABLE_THEMES = get_available_themes()

# 支持的边框样式
BORDER_STYLES = ["rounded", "single", "double", "minimal", "none"]

# 支持的语言
AVAILABLE_LANGUAGES = ["zh_CN", "en_US"]

# 支持的文件格式
SUPPORTED_FORMATS = [".txt", ".md", ".epub", ".pdf", ".mobi", ".azw", ".azw3"]