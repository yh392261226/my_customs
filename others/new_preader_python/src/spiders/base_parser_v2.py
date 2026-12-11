"""
书籍网站解析器公共基类 - 配置驱动版本
基于属性配置的灵活解析器架构
"""

import re
import time
import requests
import os
import random
from typing import Dict, Any, List, Optional, Callable
from urllib.parse import urljoin
from src.utils.logger import get_logger
from src.utils.traditional_simplified import convert_traditional_to_simplified
from src.utils.crawl_headers import (
    effective_user_agent,
    effective_window_size_arg,
    is_mobile_parser,
    mobile_user_agent,
)

logger = get_logger(__name__)

# 随机User-Agent列表（用于反爬虫）
USER_AGENTS = [
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15',
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:126.0) Gecko/20100101 Firefox/126.0',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:126.0) Gecko/20100101 Firefox/126.0',
]

class BaseParser:
    """书籍网站解析器公共基类 - 配置驱动版本"""
    
    # 子类必须定义的属性
    name: str = "未知解析器"
    description: str = "未知解析器描述"
    base_url: str = ""
    
    # 配置属性 - 子类可以重写这些属性
    title_reg: List[str] = []  # 标题正则表达式列表
    content_reg: List[str] = []  # 内容正则表达式列表
    status_reg: List[str] = []  # 状态正则表达式列表
    book_type: List[str] = ["短篇", "多章节", "短篇+多章节", "内容页内分页"]  # 支持的书籍类型

    # 内容页内分页相关配置
    content_page_link_reg: List[str] = []  # 内容页面链接正则表达式
    next_page_link_reg: List[str] = []  # 下一页链接正则表达式
    
    # 处理函数配置
    after_crawler_func: List[str] = []  # 爬取后处理函数名列表

    # P3.10：章级进度上报（单点挂钩，所有子类无需改动）
    # 回调协议：chapter_progress_callback(done, total, title)
    chapter_progress_callback: Optional[Callable[[int, int, str], None]] = None

    @property
    def chapter_count(self) -> int:
        """章节计数；子类原有的 ``+= 1`` 会自动触发一次章级进度上报。"""
        return int(getattr(self, "_chapter_count", 0))

    @chapter_count.setter
    def chapter_count(self, value: Any) -> None:
        try:
            count = max(0, int(value))
        except (TypeError, ValueError):
            count = 0
        self._chapter_count = count
        self.report_chapter_progress(count)

    def set_chapter_progress_callback(self,
                                      callback: Optional[Callable[[int, int, str], None]]) -> None:
        """注入章级进度回调；不注入或注入 None 时上报都是 no-op。"""
        self.chapter_progress_callback = callback if callable(callback) else None

    def set_chapter_progress_context(self, total: Optional[int] = None,
                                     title: Optional[str] = None) -> None:
        """设置本次解析的章数/章节名提示；只覆盖显式传入的字段。"""
        if total is not None:
            try:
                self._chapter_total_hint = max(0, int(total))
            except (TypeError, ValueError):
                self._chapter_total_hint = 0
        if title is not None:
            self._chapter_title_hint = title or ""

    def report_chapter_progress(self, done: Optional[int] = None,
                                total: Optional[int] = None,
                                title: Optional[str] = None) -> None:
        """统一安全上报点：回调缺失、参数异常或回调抛错都不影响爬取。"""
        callback = getattr(self, "chapter_progress_callback", None)
        if not callable(callback):
            return
        try:
            payload_done = self.chapter_count if done is None else done
            payload_total = getattr(self, "_chapter_total_hint", 0) if total is None else total
            payload_title = getattr(self, "_chapter_title_hint", "") if title is None else title
            callback(max(0, int(payload_done)), max(0, int(payload_total)), payload_title or "")
        except Exception as e:
            logger.debug(f"章节进度回调上报失败: {e}")
    
    def __init__(self, proxy_config: Optional[Dict[str, Any]] = None, novel_site_name: Optional[str] = None):
        """
        初始化解析器
        
        Args:
            proxy_config: 代理配置，格式为 {'enabled': bool, 'proxy_url': str}
            novel_site_name: 从数据库获取的网站名称，用于作者信息
        """
        self.session = requests.Session()
        self.proxy_config = proxy_config or {'enabled': False, 'proxy_url': ''}
        # P3.10：章级进度的内部状态由基类统一维护
        self._chapter_count = 0
        self._chapter_total_hint = 0
        self._chapter_title_hint = ""
        # 保存从数据库获取的网站名称，用于作者信息
        self.novel_site_name = novel_site_name or self.name
        
        # 随机选择User-Agent
        self.session.headers.update({
            'User-Agent': random.choice(USER_AGENTS),
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
            'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
            'Accept-Encoding': 'gzip, deflate',
            'Connection': 'keep-alive',
            'Upgrade-Insecure-Requests': '1',
            'Cache-Control': 'max-age=0'
        })
        
        # 设置请求头
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
            'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
            'Accept-Encoding': 'gzip, deflate',
            'Connection': 'keep-alive',
            'Upgrade-Insecure-Requests': '1',
            'Cache-Control': 'max-age=0'
        })

    # 繁简转换
    def _convert_traditional_to_simplified(self, text: str) -> str:
        """
        将繁体中文转换为简体中文
        
        Args:
            text: 包含繁体中文的文本
            
        Returns:
            转换为简体中文的文本
        """
        return convert_traditional_to_simplified(text)
    
    def get_novel_url(self, novel_id: str) -> str:
        """
        根据小说ID生成小说URL
        子类可以重写此方法来自定义URL格式
        
        Args:
            novel_id: 小说ID
            
        Returns:
            小说URL
        """
        return f"{self.base_url}/b/{novel_id}"
    
    def _get_url_content(self, url: str, max_retries: int = 3) -> Optional[str]:
        """
        获取URL内容，支持六层反爬虫绕过策略 + 网络检测

        策略层级：
        1. 普通请求 (requests)
        2. Cloudscraper 绕过
        3. Playwright 高级反爬虫处理
        4. CloakBrowser 浏览器指纹伪装（比 Selenium 更高级）
        5. Selenium 浏览器模拟
        6. Scrapling (最后兜底方案，强大的反爬虫能力)
        7. 失败时检测网络并等待恢复

        Args:
            url: 目标URL
            max_retries: 最大重试次数

        Returns:
            页面内容或None
        """
        proxies = None
        if self.proxy_config.get('enabled', False):
            proxy_url = self.proxy_config.get('proxy_url', '')
            if proxy_url:
                proxies = {
                    'http': proxy_url,
                    'https': proxy_url
                }

        # 「手机」爬取头：在每次抓取前重新应用一次，防止个别子类在请求前把 UA 改回桌面
        _crawl_headers = getattr(self, 'crawl_headers', None) or {}
        if _crawl_headers:
            self.session.headers.update(_crawl_headers)

        for attempt in range(max_retries):
            try:
                # 首先尝试普通请求 - 增加超时时间
                response = self.session.get(url, proxies=proxies, timeout=(15, 30))  # 连接15s，读取30s
                if response.status_code == 200:
                    # 检查内容是否为反爬虫页面
                    content = response.text

                    # 检测 Cloudflare Turnstile 等高级反爬虫机制
                    if self._detect_advanced_anti_bot(content):
                        logger.warning(f"检测到高级反爬虫机制，尝试使用 Playwright: {url}")
                        return self._get_url_content_with_playwright(url, proxies)

                    # 优先使用子类指定的编码，如果没有则使用utf-8
                    encoding = getattr(self, 'encoding', 'utf-8')
                    response.encoding = encoding
                    return response.text

                elif response.status_code == 404:
                    logger.warning(f"页面不存在: {url}")
                    return None
                elif response.status_code in [403, 429, 503]:  # 反爬虫相关状态码
                    logger.warning(f"检测到反爬虫限制 (HTTP {response.status_code})，将在重试中尝试cloudscraper: {url}")
                    # 不直接返回,让重试机制处理反爬虫
                    raise requests.exceptions.HTTPError(f"HTTP {response.status_code}", response=response)
                else:
                    logger.warning(f"HTTP {response.status_code} 获取失败: {url}")

            except requests.exceptions.RequestException as e:
                logger.warning(f"第 {attempt + 1} 次请求失败: {url}, 错误: {e}")

                # 如果是网络连接错误，检测网络并等待恢复
                if isinstance(e, (requests.exceptions.ConnectionError,
                                  requests.exceptions.Timeout,
                                  requests.exceptions.ConnectTimeout)):
                    logger.warning(f"检测到网络连接问题，开始网络检测...")
                    from src.utils.network_checker import NetworkChecker
                    NetworkChecker.check_with_retry()

                # 根据尝试次数选择不同的绕过策略
                if attempt == 0:  # 第一次失败：尝试 cloudscraper
                    try:
                        content = self._get_url_content_with_cloudscraper(url, proxies)
                        if content:
                            return content
                    except Exception as scraper_error:
                        logger.warning(f"cloudscraper也失败: {scraper_error}")
                elif attempt == 1:  # 第二次失败：尝试 playwright
                    logger.warning(f"尝试使用 Playwright 爬虫: {url}")
                    try:
                        content = self._get_url_content_with_playwright(url, proxies)
                        if content:
                            logger.info(f"Playwright 成功获取内容: {url}")
                            return content
                    except Exception as playwright_error:
                        logger.warning(f"playwright也失败: {playwright_error}")
                elif attempt == 2:  # 第三次失败：尝试 CloakBrowser -> Selenium -> Scrapling
                    # 首先尝试 CloakBrowser（高级浏览器指纹伪装）
                    logger.warning(f"尝试使用 CloakBrowser 浏览器指纹伪装: {url}")
                    try:
                        content = self._get_url_content_with_cloakbrowser(url, proxies)
                        if content:
                            logger.info(f"CloakBrowser 成功获取内容: {url}")
                            return content
                    except Exception as cloakbrowser_error:
                        logger.warning(f"CloakBrowser也失败: {cloakbrowser_error}")

                    # CloakBrowser 失败后尝试 Selenium
                    try:
                        content = self._selenium_request(url, proxies)
                        if content:
                            return content
                    except Exception as selenium_error:
                        logger.warning(f"selenium也失败: {selenium_error}")

                    # 尝试 Scrapling（作为最后的兜底方案）
                    logger.warning(f"尝试使用 Scrapling 兜底方案: {url}")
                    try:
                        content = self._get_url_content_with_scrapling(url, proxies)
                        if content:
                            logger.info(f"Scrapling 成功获取内容: {url}")
                            return content
                    except Exception as scrapling_error:
                        logger.warning(f"Scrapling也失败: {scrapling_error}")
                        # 最后一次尝试，使用普通请求
                        logger.warning(f"尝试普通请求: {url}")
                        try:
                            response = self.session.get(url, proxies=proxies, timeout=(20, 40))
                            if response.status_code == 200:
                                encoding = getattr(self, 'encoding', 'utf-8')
                                response.encoding = encoding
                                return response.text
                        except Exception as final_error:
                            logger.warning(f"最终请求失败: {final_error}")

            if attempt < max_retries - 1:
                time.sleep(2 ** attempt)  # 指数退避

        logger.error(f"所有反爬虫策略都失败: {url}")
        return None
    
    def _detect_advanced_anti_bot(self, content: str) -> bool:
        """
        检测是否存在高级反爬虫机制（如 Cloudflare Turnstile）
        
        Args:
            content: 页面内容
            
        Returns:
            是否存在高级反爬虫机制
        """
        try:
            from .playwright_crawler import detect_cloudflare_turnstile_in_content
            return detect_cloudflare_turnstile_in_content(content)
        except ImportError:
            # 如果无法导入 playwright_crawler，使用基本检测
            turnstile_patterns = [
                r'challenges\.cloudflare\.com',
                r'cf-turnstile',
                r'data-sitekey',
                r'turnstile\.cloudflare\.com'
            ]
            
            for pattern in turnstile_patterns:
                if re.search(pattern, content, re.IGNORECASE):
                    return True
            
            return False
    
    def _get_url_content_with_playwright(self, url: str, proxies: Optional[Dict[str, str]] = None) -> Optional[str]:
        """
        使用 Playwright 获取页面内容，专门处理高级反爬虫机制
        
        Args:
            url: 目标URL
            proxies: 代理配置
            
        Returns:
            页面内容或None
        """
        try:
            from .playwright_crawler import get_playwright_content
            
            # 使用 Playwright 获取内容（「手机」爬取头模式下使用手机 UA / 视口）
            return get_playwright_content(
                url, self.proxy_config, timeout=60, headless=True,
                mobile=is_mobile_parser(self),
            )
            
        except ImportError:
            logger.warning("playwright 库未安装，无法使用 Playwright 爬虫")
            return None
        except Exception as e:
            logger.warning(f"Playwright 获取页面内容失败: {url}, 错误: {e}")
            return None
    
    def _get_url_content_with_cloakbrowser(self, url: str, proxies: Optional[Dict[str, str]] = None) -> Optional[str]:
        """
        使用 CloakBrowser 浏览器指纹伪装获取页面内容
        在 Playwright 失败后尝试使用，比 Selenium 更高级的浏览器伪装

        Args:
            url: 目标URL
            proxies: 代理配置

        Returns:
            页面内容或None
        """
        try:
            # 尝试导入必要的库
            try:
                from selenium import webdriver
                from selenium.webdriver.chrome.options import Options
                from selenium.webdriver.chrome.service import Service
                from webdriver_manager.chrome import ChromeDriverManager
                from selenium.webdriver.common.by import By
                from selenium.webdriver.support.ui import WebDriverWait
                from selenium.webdriver.support import expected_conditions as EC
                from selenium.common.exceptions import TimeoutException
                from selenium.webdriver.common.desired_capabilities import DesiredCapabilities
                from selenium.webdriver.common.proxy import Proxy, ProxyType
                import time
                import random
                import re
            except ImportError:
                logger.warning("CloakBrowser 所需的库未安装，无法使用浏览器指纹伪装")
                return None

            logger.info(f"CloakBrowser 开始访问: {url}")

            # 配置Chrome选项进行高级浏览器指纹伪装
            chrome_options = Options()

            # 无头模式 - 根据需求调整
            chrome_options.add_argument('--headless')  # 默认使用无头模式，减少资源消耗

            # 高级浏览器指纹伪装 - 禁用自动化检测
            chrome_options.add_argument('--disable-blink-features=AutomationControlled')
            chrome_options.add_experimental_option("excludeSwitches", ["enable-automation"])
            chrome_options.add_experimental_option('useAutomationExtension', False)

            # 模拟真实浏览器指纹
            chrome_options.add_argument('--no-sandbox')
            chrome_options.add_argument('--disable-dev-shm-usage')
            chrome_options.add_argument('--disable-gpu')

            # 禁用不必要的功能
            chrome_options.add_argument('--disable-extensions')
            chrome_options.add_argument('--disable-plugins')
            chrome_options.add_argument('--disable-popup-blocking')
            chrome_options.add_argument('--disable-background-timer-throttling')
            chrome_options.add_argument('--disable-backgrounding-occluded-windows')
            chrome_options.add_argument('--disable-renderer-backgrounding')
            chrome_options.add_argument('--disable-features=IsolateOrigins,site-per-process')
            chrome_options.add_argument('--disable-site-isolation-trials')

            # 禁用图片和字体加载以提高速度
            chrome_options.add_argument('--blink-settings=imagesEnabled=false')
            chrome_options.add_argument('--disable-webgl')
            chrome_options.add_argument('--disable-3d-apis')

            # 随机化用户代理（模拟不同浏览器）；「手机」爬取头固定使用手机 UA
            if is_mobile_parser(self):
                user_agents = [mobile_user_agent()]
            else:
                user_agents = [
                    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36',
                    'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:126.0) Gecko/20100101 Firefox/126.0',
                    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36',
                    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15',
                    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
                    'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:125.0) Gecko/20100101 Firefox/125.0',
                ]
            chrome_options.add_argument(f'--user-agent={random.choice(user_agents)}')

            # 设置窗口大小模拟真实浏览器（随机化；「手机」爬取头使用手机分辨率）
            if is_mobile_parser(self):
                resolutions = [effective_window_size_arg(self)]
            else:
                resolutions = [
                    '--window-size=1920,1080',
                    '--window-size=1366,768',
                    '--window-size=1536,864',
                    '--window-size=1440,900',
                    '--window-size=1280,720',
                ]
            chrome_options.add_argument(random.choice(resolutions))

            # 设置代理
            if proxies:
                proxy_url = proxies.get('http') or proxies.get('https')
                if proxy_url:
                    chrome_options.add_argument(f'--proxy-server={proxy_url}')

            # 添加额外的命令行参数
            chrome_options.add_argument('--disable-blink-features=AutomationControlled')
            chrome_options.add_argument('--disable-features=TranslateUI')
            chrome_options.add_argument('--no-first-run')
            chrome_options.add_argument('--no-default-browser-check')
            chrome_options.add_argument('--disable-component-update')
            chrome_options.add_argument('--disable-default-apps')
            chrome_options.add_argument('--disable-sync')

            try:
                # 使用webdriver-manager自动管理ChromeDriver
                service = Service(ChromeDriverManager().install())
                driver = webdriver.Chrome(service=service, options=chrome_options)

                try:
                    # 执行JavaScript脚本进行高级浏览器指纹伪装
                    driver.execute_script("""
                        // 隐藏webdriver属性
                        Object.defineProperty(navigator, 'webdriver', {
                            get: () => undefined
                        });

                        // 修改navigator属性
                        Object.defineProperty(navigator, 'languages', {
                            get: () => ['zh-CN', 'zh', 'en']
                        });

                        Object.defineProperty(navigator, 'plugins', {
                            get: () => [1, 2, 3, 4, 5]
                        });

                        // 修改屏幕属性
                        Object.defineProperty(screen, 'colorDepth', {
                            get: () => 24
                        });

                        Object.defineProperty(screen, 'pixelDepth', {
                            get: () => 24
                        });

                        // 修改时区
                        Object.defineProperty(Intl.DateTimeFormat.prototype, 'resolvedOptions', {
                            get: () => {
                                return () => ({
                                    locale: 'zh-CN',
                                    timeZone: 'Asia/Shanghai'
                                });
                            }
                        });

                        // 修改硬件并发数
                        Object.defineProperty(navigator, 'hardwareConcurrency', {
                            get: () => 8
                        });
                    """)

                    # 添加随机延迟，模拟人类行为
                    initial_delay = random.uniform(1.0, 3.0)
                    time.sleep(initial_delay)

                    # 访问目标URL
                    driver.get(url)

                    # 随机延迟，模拟页面加载时间
                    page_load_delay = random.uniform(2.0, 5.0)
                    time.sleep(page_load_delay)

                    # 执行随机滚动，模拟人类浏览行为
                    for _ in range(random.randint(2, 5)):
                        scroll_height = driver.execute_script("return document.body.scrollHeight")
                        scroll_position = random.randint(0, scroll_height)
                        driver.execute_script(f"window.scrollTo(0, {scroll_position})")
                        time.sleep(random.uniform(0.5, 1.5))

                    # 检测是否是 Cloudflare 验证页面
                    page_source = driver.page_source

                    # 检查是否存在 Cloudflare Turnstile 或其他验证
                    cloudflare_patterns = [
                        r'challenges\.cloudflare\.com',
                        r'cf-turnstile',
                        r'data-sitekey',
                        r'turnstile\.cloudflare\.com',
                        r'Cloudflare.*Security',
                        r'Checking your browser',
                        r'Please wait.*accessing'
                    ]

                    has_cloudflare = False
                    for pattern in cloudflare_patterns:
                        if re.search(pattern, page_source, re.IGNORECASE):
                            has_cloudflare = True
                            break

                    if has_cloudflare:
                        logger.warning("检测到 Cloudflare 验证页面，等待验证完成")

                        # 尝试等待验证完成
                        max_wait_time = 60  # 最长等待 60 秒
                        start_time = time.time()

                        while time.time() - start_time < max_wait_time:
                            current_page_source = driver.page_source

                            # 检查验证是否通过（页面包含实际内容而不是验证页面）
                            content_indicators = [
                                r'<main',
                                r'<article',
                                r'<div.*class=.*content',
                                r'<div.*id=.*content',
                                r'<body.*>.*[\s\S]{100,}'
                            ]

                            has_content = False
                            for indicator in content_indicators:
                                if re.search(indicator, current_page_source, re.IGNORECASE):
                                    has_content = True
                                    break

                            if has_content:
                                logger.info("Cloudflare 验证已通过，获取到实际内容")
                                page_source = current_page_source
                                break

                            # 随机延迟后再次检查
                            time.sleep(random.uniform(2.0, 4.0))

                    # 获取页面内容
                    page_source = driver.page_source

                    # 检查页面内容是否有效
                    if not page_source or len(page_source.strip()) < 100:
                        logger.warning(f"CloakBrowser 获取的页面内容过短或为空: {url}")
                        return None

                    # 检查是否仍然在验证页面
                    if any(re.search(pattern, page_source, re.IGNORECASE) for pattern in cloudflare_patterns):
                        logger.warning("CloakBrowser 未能通过 Cloudflare 验证")
                        return None

                    logger.info(f"CloakBrowser 成功获取页面内容, 长度: {len(page_source)}")
                    return page_source

                except Exception as e:
                    logger.warning(f"CloakBrowser 页面操作异常: {e}", exc_info=True)
                    return None

                finally:
                    # 确保浏览器关闭
                    try:
                        driver.quit()
                    except:
                        pass

            except Exception as e:
                logger.warning(f"CloakBrowser 初始化异常: {e}", exc_info=True)
                return None

        except Exception as e:
            logger.warning(f"CloakBrowser 总体异常: {e}", exc_info=True)
            return None

    def _patch_cloudscraper_ssl(self) -> bool:
        """
        修复 cloudscraper 在 Python 3.12+ / 新版 urllib3 下的 SSL 兼容性问题。

        根因：
        cloudscraper 的 CipherSuiteAdapter 默认用 ssl.create_default_context() 创建
        ssl_context，其 check_hostname 默认是 True。当会话以 verify=False 运行时，
        urllib3 在建立连接前会把 context.verify_mode 设为 CERT_NONE，而此时
        check_hostname 仍为 True，触发 CPython 报错：
            Cannot set verify_mode to CERT_NONE when check_hostname is enabled.

        此外 cloudscraper.wrap_socket 在 server_hostname 为空时会把 check_hostname
        重新设为 True，同样与 CERT_NONE 冲突（另一种报错方向）。

        因此必须在两处强制关闭主机名校验（只修补一次，幂等）：
        1. 补 CipherSuiteAdapter.__init__：构造完默认 ssl_context 后强制
           check_hostname = False，确保 urllib3 设置 CERT_NONE 前不再冲突。
        2. 补 CipherSuiteAdapter.wrap_socket：去掉“置 check_hostname=True”的分支，
           强制关闭主机名校验后再调用原始 wrap_socket。
        """
        try:
            import cloudscraper
        except ImportError:
            return False

        adapter = getattr(cloudscraper, "CipherSuiteAdapter", None)
        if adapter is None:
            return False

        # --- 1. 补 __init__：构造完 ssl_context 后强制关闭主机名校验 ---
        if not getattr(adapter.__init__, "_cs_init_patched", False):
            _orig_init = adapter.__init__

            def _patched_init(self, *args, **kwargs):
                _orig_init(self, *args, **kwargs)
                try:
                    if self.ssl_context is not None:
                        self.ssl_context.check_hostname = False
                except Exception:
                    pass

            _patched_init._cs_init_patched = True
            adapter.__init__ = _patched_init

        # --- 2. 补 wrap_socket：去掉置 check_hostname=True 的分支 ---
        if not getattr(adapter.wrap_socket, "_cs_wrap_patched", False):
            def _patched_wrap_socket(self, *args, **kwargs):
                try:
                    self.ssl_context.check_hostname = False
                except Exception:
                    pass
                return self.ssl_context.orig_wrap_socket(*args, **kwargs)

            _patched_wrap_socket._cs_wrap_patched = True
            adapter.wrap_socket = _patched_wrap_socket

        return True

    def _patch_browserforge_headers(self) -> bool:
        """
        修复 Scrapling 依赖的 browserforge 在随机采样时抛出的
        "No headers based on this input can be generated" 错误。

        scrapling 在导入 fetchers 时会触发 fingerprints 模块级调用
        generate_headers()，该方法基于写死的浏览器版本（chrome/firefox/edge）
        随机采样，在 browserforge 1.2.x 的模型数据下经常无解而直接抛 ValueError，
        导致整个 Scrapling 兜底层在 import 阶段就崩溃。

        这里给 browserforge 的 HeaderGenerator.generate 打补丁：无解时先放宽约束
        重试，最后回退到一个固定的 Chrome UA，保证永不抛错。只修补一次（幂等）。
        """
        try:
            from browserforge.headers import HeaderGenerator, Browser
        except Exception:
            return False

        if getattr(HeaderGenerator.generate, "_bf_patched", False):
            return True

        _orig_generate = HeaderGenerator.generate
        _FALLBACK_UA = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
        )

        def _safe_generate(self, *args, **kwargs):
            try:
                return _orig_generate(self, *args, **kwargs)
            except ValueError:
                # 放宽约束后重试：仅桌面 chrome，放宽 os
                try:
                    gen = HeaderGenerator(
                        browser=[Browser(name="chrome", min_version=100, max_version=140)],
                        os=("windows", "macos", "linux"),
                        device="desktop",
                    )
                    return gen.generate()
                except Exception:
                    # 最终兜底：返回带 User-Agent 的基础头，确保不抛错
                    return {"User-Agent": _FALLBACK_UA}

        _safe_generate._bf_patched = True
        HeaderGenerator.generate = _safe_generate
        return True

    def _get_url_content_with_cloudscraper(self, url: str, proxies: Optional[Dict[str, str]] = None) -> Optional[str]:
        """
        使用cloudscraper绕过反爬虫限制获取URL内容
        
        Args:
            url: 目标URL
            proxies: 代理配置
            
        Returns:
            页面内容或None
        """
        try:
            import cloudscraper
            import urllib3
            import ssl
            import requests
            
            # 禁用SSL警告
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

            # 修复 Python 3.12+ / 新版 urllib3 下的 SSL 兼容性问题
            self._patch_cloudscraper_ssl()

            # 创建cloudscraper会话，使用最简单的配置
            try:
                # 使用最简单的方法创建cloudscraper，避免SSL配置问题
                scraper = cloudscraper.create_scraper()
                
                # 确保SSL验证被禁用
                try:
                    scraper.verify = False
                except:
                    pass  # 忽略设置失败
                
                # 设置更真实的请求头
                scraper.headers.update({
                    'User-Agent': effective_user_agent(self),
                    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
                    'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
                    'Accept-Encoding': 'gzip, deflate, br',
                    'DNT': '1',
                    'Connection': 'keep-alive',
                    'Upgrade-Insecure-Requests': '1',
                    'Sec-Fetch-Dest': 'document',
                    'Sec-Fetch-Mode': 'navigate',
                    'Sec-Fetch-Site': 'none',
                    'Cache-Control': 'max-age=0'
                })
                
                # 设置代理
                if proxies:
                    scraper.proxies = proxies
                
                # 设置更长的超时时间
                response = scraper.get(url, timeout=30)
                
                if response.status_code == 200:
                    response.encoding = 'utf-8'
                    logger.info(f"cloudscraper成功绕过反爬虫限制: {url}")
                    return response.text
                else:
                    logger.warning(f"cloudscraper请求失败 (HTTP {response.status_code}): {url}")
                    # 如果cloudscraper也失败，尝试使用requests直接请求但使用不同的User-Agent
                    return self._fallback_request(url, proxies)
                    
            except Exception as scraper_error:
                logger.warning(f"cloudscraper创建失败: {scraper_error}")
                # 使用备用方案
                return self._fallback_cloudscraper(url, proxies)
                
        except ImportError:
            logger.warning("cloudscraper库未安装，无法绕过反爬虫限制")
            return self._fallback_request(url, proxies)
        except Exception as e:
            logger.warning(f"cloudscraper请求异常: {e}")
            return self._fallback_request(url, proxies)
    
    def _fallback_cloudscraper(self, url: str, proxies: Optional[Dict[str, str]] = None) -> Optional[str]:
        """
        备用cloudscraper方案，使用最简单的配置
        
        Args:
            url: 目标URL
            proxies: 代理配置
            
        Returns:
            页面内容或None
        """
        try:
            import cloudscraper
            import urllib3
            
            # 禁用SSL警告
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

            # 修复 Python 3.12+ / 新版 urllib3 下的 SSL 兼容性问题
            self._patch_cloudscraper_ssl()

            # 使用最简单的cloudscraper配置
            scraper = cloudscraper.create_scraper()
            
            # 设置请求头
            scraper.headers.update({
                'User-Agent': effective_user_agent(self),
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
                'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
                'Accept-Encoding': 'gzip, deflate, br',
                'DNT': '1',
                'Connection': 'keep-alive',
                'Upgrade-Insecure-Requests': '1',
                'Sec-Fetch-Dest': 'document',
                'Sec-Fetch-Mode': 'navigate',
                'Sec-Fetch-Site': 'none',
                'Cache-Control': 'max-age=0'
            })
            
            # 设置代理
            if proxies:
                scraper.proxies = proxies
            
            # 设置超时
            response = scraper.get(url, timeout=30)
            
            if response.status_code == 200:
                response.encoding = 'utf-8'
                logger.info(f"备用cloudscraper成功绕过反爬虫限制: {url}")
                return response.text
            else:
                logger.warning(f"备用cloudscraper请求失败 (HTTP {response.status_code}): {url}")
                return self._fallback_request(url, proxies)
                
        except Exception as e:
            logger.warning(f"备用cloudscraper也失败: {e}")
            return self._fallback_request(url, proxies)
    
    def _fallback_request(self, url: str, proxies: Optional[Dict[str, str]] = None) -> Optional[str]:
        """
        备用请求方法，使用不同的User-Agent和策略
        
        Args:
            url: 目标URL
            proxies: 代理配置
            
        Returns:
            页面内容或None
        """
        try:
            # 创建新的会话，使用不同的User-Agent
            fallback_session = requests.Session()
            fallback_session.headers.update({
                'User-Agent': effective_user_agent(
                    self,
                    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
                    '(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36',
                ),
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
                'Accept-Encoding': 'gzip, deflate',
                'DNT': '1',
                'Connection': 'keep-alive'
            })
            
            # 禁用SSL验证
            fallback_session.verify = False
            
            # 设置代理
            if proxies:
                fallback_session.proxies = proxies
            
            response = fallback_session.get(url, timeout=15)
            
            if response.status_code == 200:
                response.encoding = 'utf-8'
                logger.info(f"备用请求成功: {url}")
                return response.text
            else:
                logger.warning(f"备用请求失败 (HTTP {response.status_code}): {url}")
                return None
                
        except Exception as e:
            logger.warning(f"备用请求异常: {e}")
            return None
    
    def _selenium_request(self, url: str, proxies: Optional[Dict[str, str]] = None) -> Optional[str]:
        """
        使用selenium + 浏览器指纹伪装作为最后的反爬虫绕过手段
        特别优化了 Cloudflare Turnstile 验证的等待逻辑
        
        Args:
            url: 目标URL
            proxies: 代理配置
            
        Returns:
            页面内容或None
        """
        try:
            from selenium import webdriver
            from selenium.webdriver.chrome.options import Options
            from selenium.webdriver.chrome.service import Service
            from webdriver_manager.chrome import ChromeDriverManager
            from selenium.webdriver.common.by import By
            from selenium.webdriver.support.ui import WebDriverWait
            from selenium.webdriver.support import expected_conditions as EC
            from selenium.common.exceptions import TimeoutException
            import time
            import re
            
            # 配置Chrome选项进行浏览器指纹伪装
            chrome_options = Options()
            
            # 无头模式（可选，根据需求开启）
            # chrome_options.add_argument('--headless')
            
            # 禁用自动化检测
            chrome_options.add_argument('--disable-blink-features=AutomationControlled')
            chrome_options.add_experimental_option("excludeSwitches", ["enable-automation"])
            chrome_options.add_experimental_option('useAutomationExtension', False)
            
            # 浏览器指纹伪装
            chrome_options.add_argument('--no-sandbox')
            chrome_options.add_argument('--disable-dev-shm-usage')
            chrome_options.add_argument('--disable-gpu')
            chrome_options.add_argument('--disable-extensions')
            chrome_options.add_argument('--disable-plugins')
            chrome_options.add_argument('--disable-popup-blocking')
            chrome_options.add_argument('--disable-background-timer-throttling')
            chrome_options.add_argument('--disable-backgrounding-occluded-windows')
            chrome_options.add_argument('--disable-renderer-backgrounding')
            
            # 不要禁用 JavaScript! Cloudflare Turnstile 需要 JavaScript 执行
            # chrome_options.add_argument('--disable-javascript')
            
            # 禁用图片加载以提高速度（但保持 JS 运行）
            chrome_options.add_argument('--disable-images')
            
            # 设置用户代理（手机爬取头模式下使用手机 UA）
            chrome_options.add_argument(f'--user-agent={effective_user_agent(self)}')
            
            # 设置窗口大小模拟真实浏览器（手机爬取头模式下使用手机分辨率）
            chrome_options.add_argument(effective_window_size_arg(self))
            
            # 设置代理
            if proxies:
                proxy_url = proxies.get('http') or proxies.get('https')
                if proxy_url:
                    chrome_options.add_argument(f'--proxy-server={proxy_url}')
            
            # 使用webdriver-manager自动管理ChromeDriver
            service = Service(ChromeDriverManager().install())
            driver = webdriver.Chrome(service=service, options=chrome_options)
            
            try:
                # 执行JavaScript脚本进一步伪装
                driver.execute_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
                
                logger.info(f"Selenium 开始访问: {url}")
                
                # 访问目标URL
                driver.get(url)
                
                # 等待初始页面加载
                time.sleep(3)
                
                # 检测是否是 Cloudflare 验证页面
                max_wait_time = 120  # 最长等待 2 分钟
                start_time = time.time()
                check_interval = 2  # 每 2 秒检查一次
                
                logger.info(f"开始检测 Cloudflare 验证状态, 最长等待 {max_wait_time} 秒")
                
                while time.time() - start_time < max_wait_time:
                    current_page_source = driver.page_source
                    
                    # 检查是否仍然在 Cloudflare 验证页面
                    has_cloudflare = 'Cloudflare' in current_page_source
                    has_turnstile = 'turnstile' in current_page_source.lower() or 'challenges.cloudflare.com' in current_page_source.lower()
                    has_ray_id = 'ray id' in current_page_source.lower() or 'cf-ray' in current_page_source.lower()
                    has_challenge = '请稍候' in current_page_source or 'challenge' in current_page_source.lower()
                    
                    # 检查是否已经通过验证（页面不再有 Cloudflare 标记）
                    if not (has_cloudflare and has_ray_id):
                        logger.info(f"Cloudflare 验证似乎已完成, 获取页面内容")
                        page_source = driver.page_source
                        
                        # 再次验证内容长度和标记
                        if page_source and len(page_source) > 1000:
                            logger.info(f"Selenium 成功获取页面内容, 长度: {len(page_source)}")
                            return page_source
                        else:
                            logger.warning(f"页面内容过短: {len(page_source)}")
                            time.sleep(check_interval)
                            continue
                    
                    # 检查是否有新的验证元素出现
                    if has_turnstile and has_challenge:
                        logger.info(f"检测到 Cloudflare Turnstile 验证, 等待自动验证...")
                    
                    # 等待一段时间再检查
                    time.sleep(check_interval)
                    elapsed = int(time.time() - start_time)
                    if elapsed % 10 == 0:  # 每 10 秒输出一次进度
                        logger.info(f"等待 Cloudflare 验证... 已等待 {elapsed} 秒")
                
                # 超时后获取最终页面内容
                logger.warning(f"等待 Cloudflare 验证超时 ({max_wait_time} 秒), 获取最终页面内容")
                page_source = driver.page_source
                
                if page_source and len(page_source) > 1000:
                    logger.warning(f"获取到页面内容 (可能未完成验证), 长度: {len(page_source)}")
                    
                    # 检查是否仍然在验证页面
                    if 'Cloudflare' in page_source and 'ray id' in page_source.lower():
                        logger.warning("页面仍显示 Cloudflare 验证, 返回 None 触发 Scrapling")
                        return None
                    
                    return page_source
                else:
                    logger.warning(f"Selenium 获取的页面内容为空或过短: {url}")
                    return None
                    
            except Exception as e:
                logger.warning(f"selenium操作异常: {e}", exc_info=True)
                return None
                
            finally:
                # 确保浏览器关闭
                try:
                    driver.quit()
                except:
                    pass
                
        except ImportError:
            logger.warning("selenium库未安装，无法使用浏览器指纹伪装")
            return None
        except Exception as e:
            logger.warning(f"selenium初始化异常: {e}", exc_info=True)
            return None
    
    def _get_url_content_with_scrapling(self, url: str, proxies: Optional[Dict[str, str]] = None) -> Optional[str]:
        """
        使用 Scrapling 获取页面内容，作为最终的兜底方案
        Scrapling 具有强大的反爬虫能力，特别是针对 Cloudflare Turnstile
        
        Args:
            url: 目标URL
            proxies: 代理配置
            
        Returns:
            页面内容或None
        """
        try:
            # 修复 Scrapling 在导入期（browserforge 1.2.x 随机采样无解）抛出的
            # "No headers based on this input can be generated" 错误，必须在
            # import scrapling.fetchers 之前打补丁
            self._patch_browserforge_headers()
            from scrapling.fetchers import Fetcher, StealthyFetcher
            

            # 构建 Scrapling 的代理配置
            scrapling_proxies = None
            if self.proxy_config.get('enabled', False):
                proxy_url = self.proxy_config.get('proxy_url', '')
                if proxy_url:
                    # Scrapling 支持字符串格式的代理
                    scrapling_proxies = proxy_url
            
            # 首先尝试使用 Fetcher (普通HTTP请求)
            try:
                logger.info(f"Scrapling Fetcher 尝试获取: {url}")
                fetcher = Fetcher()
                fetch_kwargs = {}
                if scrapling_proxies:
                    fetch_kwargs['proxies'] = {'http': scrapling_proxies, 'https': scrapling_proxies}
                # 「手机」爬取头：给 Scrapling 兜底请求也带上移动端请求头；
                # 部分 scrapling 版本不接受 headers 参数，此时退回原调用方式。
                mobile_headers = getattr(self, 'crawl_headers', None) or {}
                if mobile_headers:
                    try:
                        page = fetcher.get(url, headers=mobile_headers, **fetch_kwargs)
                    except TypeError:
                        page = fetcher.get(url, **fetch_kwargs)
                else:
                    page = fetcher.get(url, **fetch_kwargs)
                
                if page:
                    content = page.text
                    
                    # 检测是否需要使用 StealthyFetcher
                    if self._detect_advanced_anti_bot(content):
                        logger.warning(f"Fetcher 检测到反爬虫，切换到 StealthyFetcher: {url}")
                        raise Exception("需要使用 StealthyFetcher")
                    
                    logger.info(f"Scrapling Fetcher 成功获取内容: {url}")
                    return content
            except Exception as fetcher_error:
                logger.warning(f"Scrapling Fetcher 失败: {fetcher_error}")
            
            # 如果 Fetcher 失败或检测到反爬虫，使用 StealthyFetcher (高级隐身模式)
            logger.info(f"Scrapling StealthyFetcher 尝试获取: {url}")
            stealth_fetcher = StealthyFetcher()
            
            # 配置 StealthyFetcher 参数
            stealth_args = {
                'headless': True,
                'timeout': 60,
            }
            
            # 如果有代理，添加代理配置
            if scrapling_proxies:
                # StealthyFetcher 代理配置格式可能不同，这里尝试多种格式
                stealth_args['proxy'] = scrapling_proxies
            
            page = stealth_fetcher.fetch(url, **stealth_args)
            
            if page and page.text:
                content = page.text
                # 确保有实际内容
                if len(content) > 100:
                    logger.info(f"Scrapling StealthyFetcher 成功获取内容: {url}")
                    return content
                else:
                    logger.warning(f"Scrapling StealthyFetcher 获取的内容过短: {url}")
                    return None
            else:
                logger.warning(f"Scrapling StealthyFetcher 未能获取内容: {url}")
                return None
            
        except ImportError:
            logger.warning("scrapling库未安装，无法使用 Scrapling 兜底方案")
            return None
        except Exception as e:
            logger.warning(f"Scrapling 获取页面内容失败: {url}, 错误: {e}")
            return None
    
    def _clean_html_content(self, html_content: str) -> str:
        """
        清理HTML内容，提取纯文本
        这是公共方法，所有解析器都可以使用
        
        Args:
            html_content: HTML内容
            
        Returns:
            清理后的纯文本
        """
        import html
        
        # 优先清除所有的<a></a>标签及其内容
        clean_text = re.sub(r'<a[^>]*>.*?</a>', '', html_content, flags=re.IGNORECASE | re.DOTALL)
        # 先移除<style>标签及其内容
        clean_text = re.sub(r'<style[^>]*>.*?</style>', '', clean_text, flags=re.IGNORECASE | re.DOTALL)
        # 移除<script>标签及其内容
        clean_text = re.sub(r'<script[^>]*>.*?</script>', '', clean_text, flags=re.IGNORECASE | re.DOTALL)
        # 移除其他HTML标签
        clean_text = re.sub(r'<[^>]+>', '', clean_text)
        
        # 使用html.unescape解码所有HTML实体
        clean_text = html.unescape(clean_text)
        
        # 替换剩余的特殊空白字符
        clean_text = clean_text.replace('\xa0', ' ')
        
        # 清理多余空白字符
        clean_text = re.sub(r'\s+', ' ', clean_text)
        return clean_text.strip()
    
    def _extract_with_regex(self, content: str, regex_list: List[str]) -> str:
        """
        使用正则表达式列表提取内容
        按顺序尝试每个正则，返回第一个有内容的匹配结果
        
        Args:
            content: 要提取的内容
            regex_list: 正则表达式列表
            
        Returns:
            提取的内容
        """
        for regex in regex_list:
            matches = re.findall(regex, content, re.IGNORECASE | re.DOTALL)
            for match in matches:
                extracted = match.strip() if isinstance(match, str) else match[0].strip() if match else ""
                if extracted:  # 确保内容不是空的
                    return extracted
        return ""
    
    def _detect_book_type(self, content: str) -> str:
        """
        自动检测书籍类型（短篇/多章节/内容页内分页）
        子类可以重写此方法来自定义检测逻辑
        
        Args:
            content: 页面内容
            
        Returns:
            书籍类型
        """
        # 检测内容页内分页模式（如87nb网站）
        content_page_patterns = [
            r'开始阅读|开始阅读',
            r'<a[^>]*href="[^"]*ltxs[^"]*"[^>]*>',
            r'<a[^>]*rel="next"[^>]*>下一',
            r'下一章|下一页'
        ]
        
        for pattern in content_page_patterns:
            if re.search(pattern, content, re.IGNORECASE):
                return "内容页内分页"
        
        # 检测多章节的常见模式
        multi_chapter_patterns = [
            r'章节列表|chapter.*list',
            r'第\s*\d+\s*章',
            r'目录|contents',
            r'<div[^>]*class="[^"]*chapter[^"]*"[^>]*>',
            r'<ul[^>]*class="[^"]*chapters[^"]*"[^>]*>'
        ]
        
        for pattern in multi_chapter_patterns:
            if re.search(pattern, content, re.IGNORECASE):
                return "多章节"
        
        # 检测短篇的常见模式
        short_story_patterns = [
            r'短篇|short.*story',
            r'单篇|single.*chapter',
            r'全文|full.*text'
        ]
        
        for pattern in short_story_patterns:
            if re.search(pattern, content, re.IGNORECASE):
                return "短篇"
        
        # 默认返回短篇
        return "短篇"
    
    def _execute_after_crawler_funcs(self, content: str) -> str:
        """
        执行爬取后处理函数
        按照配置顺序执行处理函数
        
        Args:
            content: 原始内容
            
        Returns:
            处理后的内容
        """
        processed_content = content
        
        for func_name in self.after_crawler_func:
            if hasattr(self, func_name):
                func = getattr(self, func_name)
                if callable(func):
                    try:
                        processed_content = func(processed_content)
                    except Exception as e:
                        logger.warning(f"执行处理函数 {func_name} 失败: {e}")
        
        return processed_content
    
    def parse_novel_list(self, url: str) -> List[Dict[str, Any]]:
        """
        解析小说列表页
        子类必须实现此方法
        
        Args:
            url: 小说列表页URL
            
        Returns:
            小说信息列表
        """
        raise NotImplementedError("子类必须实现 parse_novel_list 方法")
    
    def get_homepage_meta(self, novel_id: str) -> Optional[Dict[str, str]]:
        """
        获取书籍首页的标题、简介与状态
        使用配置的正则表达式自动提取
        
        Args:
            novel_id: 小说ID
            
        Returns:
            包含标题、简介、状态的字典
        """
        novel_url = self.get_novel_url(novel_id)
        content = self._get_url_content(novel_url)
        
        if not content:
            return None
        
        # 自动检测书籍类型
        book_type = self._detect_book_type(content)
        
        # 使用配置的正则提取标题
        title = self._extract_with_regex(content, self.title_reg)
        
        # 使用配置的正则提取状态
        status = self._extract_with_regex(content, self.status_reg)
        
        return {
            "title": title or "未知标题",
            "desc": f"{book_type}小说",
            "status": status or "未知状态"
        }
    
    def parse_novel_detail(self, novel_id: str) -> Dict[str, Any]:
        """
        解析小说详情并抓取小说内容
        根据检测到的书籍类型自动选择处理方式
        
        Args:
            novel_id: 小说ID
            
        Returns:
            小说详情信息
        """
        # 重置章节计数器，防止跨书籍或重试时计数延续
        self.chapter_count = 0
        
        novel_url = self.get_novel_url(novel_id)
        content = self._get_url_content(novel_url)
        
        if not content:
            raise Exception(f"无法获取小说页面: {novel_url}")
        
        # 自动检测书籍类型
        book_type = self._detect_book_type(content)
        
        # 提取标题
        title = self._extract_with_regex(content, self.title_reg)
        if not title:
            raise Exception("无法提取小说标题")
        
        logger.info(f"开始处理 [ {title} ] - 类型: {book_type}")
        
        # 根据书籍类型选择处理方式
        if book_type == "多章节":
            novel_content = self._parse_multichapter_novel(content, novel_url, title)
        elif book_type == "内容页内分页":
            novel_content = self._parse_content_pagination_novel(content, novel_url, title)
        else:
            novel_content = self._parse_single_chapter_novel(content, novel_url, title)
        
        logger.info(f'[ {title} ] 完成')
        return novel_content
    
    def parse_novel_detail_incremental(self, novel_id: str, start_url: str, title: str = None, author: str = None, start_index: int = 0) -> Dict[str, Any]:
        """
        增量爬取：从指定URL开始爬取新章节
        
        Args:
            novel_id: 小说ID
            start_url: 起始章节的URL（最后一章的链接）
            title: 小说标题（可选）
            author: 作者（可选）
            start_index: 起始章节索引（从0开始）
        
        Returns:
            小说详情信息（只包含新章节）
        
        Raises:
            NotImplementedError: 子类必须实现此方法
        """
        # 子类必须实现增量爬取逻辑
        raise NotImplementedError("子类必须实现增量爬取逻辑")
    
    def _parse_single_chapter_novel(self, content: str, novel_url: str, title: str) -> Dict[str, Any]:
        """解析单章节小说"""
        # 使用配置的正则提取内容
        chapter_content = self._extract_with_regex(content, self.content_reg)
        
        if not chapter_content:
            raise Exception("无法提取小说内容")
        
        # 执行爬取后处理函数
        processed_content = self._execute_after_crawler_funcs(chapter_content)
        
        return {
            'title': title,
            'author': self.novel_site_name,
            'novel_id': self._extract_novel_id_from_url(novel_url),
            'url': novel_url,
            'chapters': [{
                'chapter_number': 1,
                'title': title,
                'content': processed_content,
                'url': novel_url
            }]
        }
    
    @staticmethod
    def _chinese_numeral_to_int(text: str) -> int:
        """
        将中文数字转换为整数，支持 一~十、十一~九十九、一百零五 等

        Args:
            text: 中文数字字符串，如 "十"、"二十三"、"一百零五"

        Returns:
            对应的整数，解析失败返回 None
        """
        digit_map = {'零': 0, '一': 1, '二': 2, '两': 2, '三': 3, '四': 4,
                     '五': 5, '六': 6, '七': 7, '八': 8, '九': 9}
        unit_map = {'十': 10, '百': 100, '千': 1000}

        result = 0
        current = 0
        has_digit = False
        for ch in text:
            if ch in digit_map:
                current = digit_map[ch]
                has_digit = True
            elif ch in unit_map:
                if current == 0:
                    current = 1  # 处理 "十五" 这种"十"开头的情况
                result += current * unit_map[ch]
                current = 0
                has_digit = True
            elif ch == '零':
                continue
            else:
                return None  # 含非中文数字字符，解析失败

        return result + current if has_digit else None

    def _extract_chapter_number_from_title(self, title: str) -> int:
        """
        从章节标题中提取章节编号
        
        Args:
            title: 章节标题
            
        Returns:
            章节编号
        """
        # 尝试从标题中提取章节编号
        # 例如: 第1章 美女班長 -> 提取 1
        # 或者: 第一章 美女班長 -> 提取 1（支持中文数字）
        # 或者: 第3卷 第5章 标题 -> 提取 5
        patterns = [
            r'第(\d+)章',  # 第1章
            r'第(\d+)节',  # 第1节
            r'第(\d+)回',  # 第1回
            r'第([零一二两三四五六七八九十百千]+)章',  # 第十章
            r'第([零一二两三四五六七八九十百千]+)节',  # 第十节
            r'第([零一二两三四五六七八九十百千]+)回',  # 第十回
            r'第(\d+)卷\s*第(\d+)章',  # 第1卷第5章 -> 提取5
        ]

        for pattern in patterns:
            match = re.search(pattern, title)
            if match:
                # 对于"第x卷第y章"模式，我们想要y（章号）
                groups = match.groups()
                raw = groups[-1]  # 取最后一个匹配的数字
                if raw.isdigit():
                    return int(raw)
                # 中文数字转整数，如 "十" -> 10
                num = self._chinese_numeral_to_int(raw)
                if num is not None:
                    return num
        
        # 如果标题中没有明确的章节号，尝试其他方法
        # 例如: "1. 标题" 或 "01 标题"
        general_patterns = [
            r'^(\d+)\.',
            r'^(\d+)\s',
            r'chapter\s*(\d+)',
        ]
        
        for pattern in general_patterns:
            match = re.search(pattern, title, re.IGNORECASE)
            if match:
                return int(match.group(1))
        
        # 检查特殊章节格式
        # 序章、楔子、前言等通常排在最前面
        special_patterns = [
            (r'序章|序言|引言', 1),
            (r'楔子', 2),
            (r'前言|引子', 3),
            (r'后记|尾声', 99997),
            (r'番外|外传', 99998),
        ]
        
        for pattern, default_num in special_patterns:
            if re.search(pattern, title, re.IGNORECASE):
                return default_num
        
        # 如果都找不到，返回一个大数，使其排在最后
        return 99999
    
    def _sort_chapters_by_number(self, chapter_links: List[Dict[str, str]]) -> None:
        """
        按章节编号对章节链接列表进行排序

        注意：只有当大多数章节能解析出真实编号时才执行排序，
        否则保持页面原有的章节顺序（避免番外/后记等特殊章节被错误前置）。

        Args:
            chapter_links: 章节链接列表，会被原地排序
        """
        # P3.10：章节列表长度即总章数，作为所有子 parser 共用的单一上报点
        self.set_chapter_progress_context(total=len(chapter_links))
        self.report_chapter_progress(self.chapter_count)
        numbers = [self._extract_chapter_number_from_title(c.get('title', '')) for c in chapter_links]
        # 90000以下视为真实解析出的编号（90000以上为序章/番外等特殊标记）
        real_count = sum(1 for n in numbers if n < 90000)
        if real_count >= max(2, len(numbers) // 2):
            chapter_links.sort(key=lambda x: self._extract_chapter_number_from_title(x.get('title', '')))
    
    def _parse_multichapter_novel(self, content: str, novel_url: str, title: str) -> Dict[str, Any]:
        """解析多章节小说"""
        # 子类必须实现多章节解析逻辑
        raise NotImplementedError("子类必须实现多章节解析逻辑")
    
    def save_to_file(self, novel_content: Dict[str, Any], storage_folder: str) -> str:
        """
        将小说内容保存到文件
        
        Args:
            novel_content: 小说内容字典
            storage_folder: 存储文件夹
            
        Returns:
            文件路径
        """
        # 标记本次保存是否命中已存在的文件（避免把哨兵字符串写入数据库）
        self._last_save_collided = False
        
        # 生成文件名（使用标题，避免特殊字符，限制长度）
        title = novel_content.get('title', '未知标题')
        # 清理文件名中的特殊字符
        clean_title = re.sub(r'[<>:"/\\|?*]', '_', title)
        # 限制文件名长度，避免过长
        if len(clean_title) > 50:
            clean_title = clean_title[:50] + '...'
        # 添加网站标识
        site_name = getattr(self, 'novel_site_name', 'unknown')
        # 按「来源网站 / 书名首字母」分层存储，避免单一目录堆积过多文件
        from src.utils.storage_layout import get_crawl_storage_dir
        storage_dir = get_crawl_storage_dir(storage_folder, site_name, title)
        os.makedirs(storage_dir, exist_ok=True)
        filename = f"{site_name}_{clean_title}"
        file_path = os.path.join(storage_dir, f"{filename}.txt")
        
        # 文件名冲突处理：同一标题可能对应不同书籍/分卷（如各分卷章节区间都是 1-3），
        # 必须为冲突项生成唯一路径，否则多条爬取记录会指向同一文件，
        # 合并时前面删除源文件会导致后面找不到，甚至误用错误内容。
        if os.path.exists(file_path):
            novel_id = str(novel_content.get('novel_id') or '')
            safe_id = re.sub(r'[<>:"/\\|?*]', '_', novel_id) if novel_id else ''
            # 优先用 novel_id 区分，保证同一本书重新爬取时文件名稳定
            candidate = file_path[:-4] + (f'_{safe_id}.txt' if safe_id else '_1.txt')
            n = 2
            while os.path.exists(candidate):
                candidate = file_path[:-4] + (f'_{safe_id}_{n}.txt' if safe_id else f'_{n}.txt')
                n += 1
            file_path = candidate
            self._last_save_collided = False
        

        # 写入文件：总开关与本站开关都开启时才按内容自动切分章节并统一排版，
        # 否则保留网站返回的原始正文与换行
        from src.utils.book_typeset import build_body_auto

        body = build_body_auto(title, novel_content, getattr(self, 'format_enabled', True))
        if not novel_content.get('chapters') and not novel_content.get('total_content') \
                and not novel_content.get('content'):
            logger.warning(f"小说内容为空，仅保存标题: {title}")

        with open(file_path, 'w', encoding='utf-8') as f:
            f.write(body)

        logger.info(f"小说已保存到: {file_path}")
        return file_path
    
    def _extract_novel_id_from_url(self, url: str) -> str:
        """从URL中提取小说ID"""
        # 默认实现：从URL中提取文件名部分作为ID
        import os
        filename = os.path.basename(url)
        if '.' in filename:
            filename = filename.rsplit('.', 1)[0]
        return filename or "unknown"
    
    def _parse_content_pagination_novel(self, content: str, novel_url: str, title: str) -> Dict[str, Any]:
        """
        解析内容页内分页模式的小说（如87nb网站）
        
        Args:
            content: 页面内容
            novel_url: 小说URL
            title: 小说标题
            
        Returns:
            小说详情信息
        """
        # 提取内容页面链接
        content_page_url = self._extract_content_page_url(content)
        if not content_page_url:
            raise Exception("无法找到内容页面链接")
        
        # 构建完整的内容页面URL
        full_content_url = f"{self.base_url}{content_page_url}"
        
        # 创建小说内容
        novel_content = {
            'title': title,
            'author': self.novel_site_name,
            'novel_id': self._extract_novel_id_from_url(novel_url),
            'url': novel_url,
            'chapters': []
        }
        
        # 抓取所有章节内容（通过内容页内分页）
        self._get_all_content_pages(full_content_url, novel_content)
        
        return novel_content
    
    def _extract_content_page_url(self, content: str) -> Optional[str]:
        """
        从页面内容中提取内容页面URL
        
        Args:
            content: 页面内容
            
        Returns:
            内容页面URL或None
        """
        # 使用配置的正则表达式提取内容页面链接
        if self.content_page_link_reg:
            for pattern in self.content_page_link_reg:
                match = re.search(pattern, content, re.IGNORECASE)
                if match:
                    return match.group(1)
        
        # 默认模式：查找"开始阅读"链接
        patterns = [
            r'<a[^>]*href="([^"]*ltxs[^"]*)"[^>]*>开始阅读</a>',
            r'<a[^>]*href="([^"]*)"[^>]*>开始阅读</a>',
            r'<a[^>]*href="([^"]*)"[^>]*>阅读全文</a>'
        ]
        
        for pattern in patterns:
            match = re.search(pattern, content, re.IGNORECASE)
            if match:
                return match.group(1)
        
        return None
    
    def _get_all_content_pages(self, start_url: str, novel_content: Dict[str, Any]) -> None:
        """
        抓取所有内容页面（通过内容页内分页）
        
        Args:
            start_url: 起始内容页面URL
            novel_content: 小说内容字典
        """
        current_url = start_url
        self.chapter_count = 0
        
        while current_url:
            logger.info(f"正在爬取第 {self.chapter_count + 1} 页: {current_url}")
            
            # 获取页面内容
            page_content = self._get_url_content(current_url)
            
            if page_content:
                # 提取章节内容
                chapter_content = self._extract_with_regex(page_content, self.content_reg)
                
                if chapter_content:
                    # 执行爬取后处理函数
                    processed_content = self._execute_after_crawler_funcs(chapter_content)
                    
                    # P3.10：先设置章节名提示，属性 setter 随后自动上报
                    self.set_chapter_progress_context(title=f"第 {self.chapter_count + 1} 页")
                    self.chapter_count += 1  # 只在成功添加章节后才增加计数
                    novel_content['chapters'].append({
                        'chapter_number': self.chapter_count,
                        'title': f"第 {self.chapter_count} 页",
                        'content': processed_content,
                        'url': current_url
                    })
                    logger.info(f"✓ 第 {self.chapter_count} 页抓取成功")
                else:
                    logger.warning(f"✗ 页内容提取失败: {current_url}")
            else:
                logger.warning(f"✗ 页抓取失败: {current_url}")
            
            # 获取下一页URL
            next_url = self._get_next_page_url(page_content, current_url)
            current_url = next_url
            
            # 页面间延迟
            time.sleep(1)
    
    def _get_next_page_url(self, content: str, current_url: str) -> Optional[str]:
        """
        获取下一页URL
        
        Args:
            content: 当前页面内容
            current_url: 当前页面URL
            
        Returns:
            下一页URL或None
        """
        # 使用配置的正则表达式提取下一页链接
        if self.next_page_link_reg:
            for pattern in self.next_page_link_reg:
                match = re.search(pattern, content, re.IGNORECASE)
                if match:
                    return match.group(1)
        
        # 默认模式：查找"下一章"或"下一页"链接
        patterns = [
            r'<a[^>]*rel="next"[^>]*href="([^"]*)"[^>]*>',
            r'<a[^>]*href="([^"]*)"[^>]*>下一[章节页]</a>',
            r'<a[^>]*href="([^"]*)"[^>]*>下一[章节页]</a>'
        ]
        
        for pattern in patterns:
            match = re.search(pattern, content, re.IGNORECASE)
            if match:
                next_url = match.group(1)
                # 构建完整URL
                if next_url.startswith('/'):
                    return f"{self.base_url}{next_url}"
                elif next_url.startswith('http'):
                    return next_url
                else:
                    # 相对路径处理
                    import os
                    base_dir = os.path.dirname(current_url)
                    return f"{base_dir}/{next_url}"
        
        return None

    @staticmethod
    def create_cms_t1_parser(site_data: Dict[str, Any], proxy_config: Optional[Dict[str, Any]] = None):
        """
        创建CMS T1解析器实例的工厂方法
        
        Args:
            site_data: 数据库中的网站数据
            proxy_config: 代理配置
            
        Returns:
            CMS T1解析器实例
        """
        from .cms_t1_v2 import CmsT1Parser
        return CmsT1Parser.create_from_site_data(site_data, proxy_config)
    
    @staticmethod
    def create_cms_t2_parser(site_data: Dict[str, Any], proxy_config: Optional[Dict[str, Any]] = None):
        """
        创建CMS T2解析器实例的工厂方法
        
        Args:
            site_data: 数据库中的网站数据
            proxy_config: 代理配置
            
        Returns:
            CMS T2解析器实例
        """
        from .cms_t2_v2 import CmsT2Parser
        return CmsT2Parser.create_from_site_data(site_data, proxy_config)
    
    @staticmethod
    def create_cms_t3_parser(site_data: Dict[str, Any], proxy_config: Optional[Dict[str, Any]] = None):
        """
        创建CMS T3解析器实例的工厂方法
        
        Args:
            site_data: 数据库中的网站数据
            proxy_config: 代理配置
            
        Returns:
            CMS T3解析器实例
        """
        from .cms_t3_v2 import CmsT3Parser
        return CmsT3Parser.create_from_site_data(site_data, proxy_config)
    
    @staticmethod
    def create_cms_t4_parser(site_data: Dict[str, Any], proxy_config: Optional[Dict[str, Any]] = None):
        """
        创建CMS T4解析器实例的工厂方法
        
        Args:
            site_data: 数据库中的网站数据
            proxy_config: 代理配置
            
        Returns:
            CMS T4解析器实例
        """
        from .cms_t4_v2 import CmsT4Parser
        return CmsT4Parser.create_from_site_data(site_data, proxy_config)
    
    @staticmethod
    def create_cms_t5_parser(site_data: Dict[str, Any], proxy_config: Optional[Dict[str, Any]] = None):
        """
        创建CMS T5解析器实例的工厂方法
        
        Args:
            site_data: 数据库中的网站数据
            proxy_config: 代理配置
            
        Returns:
            CMS T5解析器实例
        """
        from .cms_t5_v2 import CmsT5Parser
        return CmsT5Parser.create_from_site_data(site_data, proxy_config)
    
    @staticmethod
    def create_cms_t6_parser(site_data: Dict[str, Any], proxy_config: Optional[Dict[str, Any]] = None):
        """
        创建CMS T6解析器实例的工厂方法
        
        Args:
            site_data: 数据库中的网站数据
            proxy_config: 代理配置
            
        Returns:
            CMS T6解析器实例
        """
        from .cms_t6_v2 import CmsT6Parser
        return CmsT6Parser.create_from_site_data(site_data, proxy_config)