"""
网络检测工具模块
提供网络连通性检测功能，支持递增退避策略
"""

import time
import socket
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, Optional
from urllib.error import URLError, HTTPError

import requests

from src.utils.logger import get_logger

logger = get_logger(__name__)


class NetworkChecker:
    """网络检测器"""

    # 递增等待时间序列（秒）：3, 6, 12, 24, 48, ... 直到 5 分钟（300秒）
    # 超过 300 秒后回到 3、6、12、24 秒的循环
    RETRY_DELAYS = [3, 6, 12, 24, 48, 96, 192, 300, 3, 6, 12, 24, 48, 96, 192, 300]

    @staticmethod
    def check_network_connectivity(timeout: int = 5) -> bool:
        """
        检查网络连通性

        尝试多个可靠的检测方法来检测网络连通性：
        1. TCP 连接到公共 DNS（8.8.8.8:53）- 测试基础网络连接
        2. DNS 解析测试（解析 www.baidu.com）- 测试 DNS 服务
        3. HTTP 请求（访问 www.baidu.com）- 测试完整网络访问

        Args:
            timeout: 连接超时时间（秒）

        Returns:
            True: 网络通畅
            False: 网络不通
        """
        # 方法1: 尝试 TCP 连接到公共 DNS
        try:
            # 尝试连接 Google DNS (8.8.8.8) 的 53 端口
            # 这个方法不依赖 DNS 解析，直接使用 IP 地址
            socket.setdefaulttimeout(timeout)
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.connect(("8.8.8.8", 53))
            sock.close()
            logger.debug(f"网络检测通过 (TCP DNS 连接成功)")
        except (socket.timeout, socket.error) as e:
            logger.warning(f"TCP DNS 连接失败: {e}")
            return False

        # 方法2: 尝试 DNS 解析
        try:
            # 尝试解析域名，测试 DNS 服务是否正常
            socket.gethostbyname("www.baidu.com")
            logger.debug(f"网络检测通过 (DNS 解析成功)")
        except socket.gaierror as e:
            logger.warning(f"DNS 解析失败: {e}")
            return False

        # 方法3: 尝试 HTTP 请求到百度
        try:
            urllib.request.urlopen("http://www.baidu.com", timeout=timeout)
            logger.debug(f"网络检测通过 (HTTP 请求成功)")
            return True
        except (URLError, HTTPError, socket.timeout) as e:
            logger.warning(f"HTTP 请求失败: {e}")
            return False

    @staticmethod
    def wait_for_network_forever() -> None:
        """
        无限等待网络恢复，使用递增退避策略
        直到人为停止或程序退出

        按照用户要求的策略：
        1. 3、6、12、24、48、96、192、300 秒递增
        2. 达到 300 秒（5 分钟）后，回到 3、6、12、24、48... 循环
        3. 每次检测通过后立即返回
        4. 持续循环检测，直到网络恢复或人为停止
        """
        delay_index = 0
        delay_count = 0

        logger.info("开始网络检测，等待网络恢复...")

        while True:
            # 获取当前延迟时间
            delay = NetworkChecker.RETRY_DELAYS[delay_index % len(NetworkChecker.RETRY_DELAYS)]

            # 检查网络
            if NetworkChecker.check_network_connectivity():
                logger.info(f"网络已恢复！共检测 {delay_count + 1} 次")
                return

            # 记录检测失败
            delay_count += 1
            logger.warning(f"第 {delay_count} 次网络检测失败，{delay} 秒后重试...")

            # 等待
            time.sleep(delay)
            delay_index += 1

    @staticmethod
    def check_with_retry() -> None:
        """
        检查网络，如果不通则等待恢复（带递增退避）
        持续循环检测，直到网络恢复或人为停止

        这是主要使用的接口方法，封装了检测+等待的逻辑
        """
        # 先进行快速检测
        if NetworkChecker.check_network_connectivity():
            return

        # 快速检测失败，启动等待恢复流程
        logger.warning("网络检测失败，开始递增退避等待...")
        NetworkChecker.wait_for_network_forever()


# ---------------------------------------------------------------------------
# N3 / P3.11：代理探测公共服务（UI 与后台爬取的唯一网络出口）
# ---------------------------------------------------------------------------
# 单次请求预算：连接 1.5s + 读取 2.5s = 4s，保证断网 5 秒内返回失败。
DEFAULT_PROXY_TEST_URL = "https://www.baidu.com"
PROXY_TEST_CONNECT_TIMEOUT = 1.5
PROXY_TEST_READ_TIMEOUT = 2.5
# 偶发 TLS/连接抖动（如 SSLEOFError）不应直接判代理不可用：最多再试 2 次，
# 重试超时收紧到 1.0s / 1.5s，断网等确定性失败仍快速返回。
PROXY_TEST_MAX_ATTEMPTS = 3
PROXY_TEST_RETRY_CONNECT_TIMEOUT = 1.0
PROXY_TEST_RETRY_READ_TIMEOUT = 1.5
PROXY_TEST_BACKOFF = (0.15, 0.35)
PROXY_TEST_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
    'Connection': 'keep-alive',
}


def build_proxy_url(proxy_data: Optional[Dict[str, Any]]) -> str:
    """从代理配置字典构造 URL（纯函数）；已有 ``proxy_url`` 时直接复用。"""
    data = proxy_data or {}
    raw = str(data.get("proxy_url") or "").strip()
    if raw:
        return raw
    proxy_type = str(data.get("type") or "http").strip().lower() or "http"
    host = str(data.get("host") or "").strip()
    port = str(data.get("port") or "").strip()
    if not host or not port:
        return ""
    username = str(data.get("username") or "").strip()
    password = str(data.get("password") or "").strip()
    auth = f"{username}:{password}@" if username and password else ""
    return f"{proxy_type}://{auth}{host}:{port}"


def resolve_proxy_test_url(config: Optional[Dict[str, Any]],
                           default: str = DEFAULT_PROXY_TEST_URL) -> str:
    """从配置读取 ``crawler.proxy_test_url``（纯函数）；缺项/非法回退默认值。"""
    crawler = (config or {}).get("crawler") or {}
    raw = str(crawler.get("proxy_test_url") or "").strip()
    return raw if raw.lower().startswith(("http://", "https://")) else default


@dataclass
class ProxyCheckResult:
    """代理探测结果快照（纯数据）。"""

    ok: bool
    message: str = ""
    elapsed: float = 0.0
    test_url: str = ""
    attempts: int = 1


def _is_transient_proxy_error(exc: Exception) -> bool:
    """是否为偶发 TLS/连接抖动；鉴权失败（407）等确定性错误不重试。"""
    if isinstance(exc, (requests.exceptions.SSLError,
                        requests.exceptions.ConnectionError,
                        requests.exceptions.ChunkedEncodingError,
                        requests.exceptions.Timeout)):
        return "407" not in str(exc)
    return False


def check_proxy(proxy_config: Optional[Dict[str, Any]], *,
                test_url: Optional[str] = None,
                config: Optional[Dict[str, Any]] = None,
                getter: Optional[Any] = None) -> ProxyCheckResult:
    """同步探测代理连通性；设计上只在 worker 线程调用（总预算 ≤ 4s）。

    ``getter`` 可注入以便测试；``test_url`` 未显式给出时从配置解析，配置读取
    失败也能回退到默认探测地址，不会把异常抛给 UI。
    """
    cfg = dict(proxy_config or {})
    proxy_url = str(cfg.get("proxy_url") or "").strip()
    url = test_url or resolve_proxy_test_url(config)
    if not proxy_url:
        return ProxyCheckResult(False, "代理地址为空", 0.0, url)
    if not cfg.get("enabled", False):
        return ProxyCheckResult(False, "代理未启用", 0.0, url)

    request = getter or requests.get
    started = time.time()
    last_err = ""
    for attempt in range(1, PROXY_TEST_MAX_ATTEMPTS + 1):
        if attempt > 1:
            time.sleep(PROXY_TEST_BACKOFF[min(attempt - 2, len(PROXY_TEST_BACKOFF) - 1)])
        connect_timeout = (PROXY_TEST_CONNECT_TIMEOUT if attempt == 1
                           else PROXY_TEST_RETRY_CONNECT_TIMEOUT)
        read_timeout = (PROXY_TEST_READ_TIMEOUT if attempt == 1
                        else PROXY_TEST_RETRY_READ_TIMEOUT)
        try:
            response = request(
                url,
                proxies={"http": proxy_url, "https": proxy_url},
                timeout=(connect_timeout, read_timeout),
                stream=True,
                headers=PROXY_TEST_HEADERS,
            )
            raw = getattr(response, "raw", None)
            if raw is not None and callable(getattr(raw, "read", None)):
                raw.read(1024)
            status = getattr(response, "status_code", 0)
            elapsed = time.time() - started
            close = getattr(response, "close", None)
            if callable(close):
                close()
            if status == 200:
                msg = "代理可用" if attempt == 1 else f"代理可用（重试 {attempt - 1} 次后成功）"
                return ProxyCheckResult(True, msg, elapsed, url, attempt)
            return ProxyCheckResult(False, f"探测返回状态码 {status}", elapsed, url, attempt)
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
            if not _is_transient_proxy_error(e) or attempt == PROXY_TEST_MAX_ATTEMPTS:
                return ProxyCheckResult(False, last_err, time.time() - started, url, attempt)
    return ProxyCheckResult(False, last_err, time.time() - started, url, PROXY_TEST_MAX_ATTEMPTS)


class ProxyCheckWorker:
    """``TaskWorker`` 协议实现：把阻塞探测放进 TaskService 线程，结果留在实例上。"""

    def __init__(self, proxy_config: Optional[Dict[str, Any]], *,
                 test_url: Optional[str] = None,
                 config: Optional[Dict[str, Any]] = None,
                 getter: Optional[Any] = None):
        self._proxy_config = dict(proxy_config or {})
        self._test_url = test_url
        self._config = config
        self._getter = getter
        self.result: Optional[ProxyCheckResult] = None

    def __call__(self, context: Any) -> None:
        self.result = check_proxy(
            self._proxy_config, test_url=self._test_url,
            config=self._config, getter=self._getter,
        )
