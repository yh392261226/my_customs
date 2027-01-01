"""
后台爬取管理器
支持异步后台爬取，页面切换时继续爬取，全局状态通知
"""

import asyncio
import os
import re
import time
from typing import Dict, Any, List, Optional, Callable
from dataclasses import dataclass
from enum import Enum
import threading
from datetime import datetime

from src.core.task_service import TaskCancelled, TaskError, TaskStatus, TaskWorker
from src.utils.error_codes import (
    CrawlErrorClassifier,
    DEFAULT_CRAWL_ERROR_CLASSIFIER,
    ErrorCode,
)
from src.utils.logger import get_logger
from src.locales.i18n_manager import get_global_i18n

logger = get_logger(__name__)

# 任务来源：manual = 页面手动触发；one_click = 一键爬取后台批量任务
CRAWL_SOURCE_MANUAL = "manual"
CRAWL_SOURCE_ONE_CLICK = "one_click"
CRAWL_SOURCE_BATCH_RETRY = "batch_retry"

class CrawlStatus(Enum):
    """爬取状态枚举"""
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    STOPPED = "stopped"

@dataclass
class CrawlTask:
    """爬取任务"""
    task_id: str
    site_id: int
    novel_ids: List[str]
    proxy_config: Dict[str, Any]
    status: CrawlStatus = CrawlStatus.PENDING
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    progress: int = 0
    total: int = 0
    current_novel_id: Optional[str] = None
    # P3.10：章级细粒度进度；全为缺省值时 UI 自动回退书籍级 i/n
    current_chapter: int = 0
    chapter_total: int = 0
    chapter_title: str = ""
    speed: float = 0.0  # 章/秒
    success_count: int = 0
    failed_count: int = 0
    error_message: Optional[str] = None
    parser_override: Optional[str] = None  # 临时覆盖的解析器名称（不写入数据库）
    force: bool = False  # 是否强制爬取（跳过连续失败次数限制，用于手动重试）
    source: str = CRAWL_SOURCE_MANUAL  # 任务来源，one_click 任务的通知不会广播到各页面 UI


# ---------------------------------------------------------------------------
# N3 / P3.7：爬取任务接入 TaskService 的适配层
# ---------------------------------------------------------------------------
# 旧契约（两参数状态回调、五参数逐本成功通知、CrawlStatus、返回 uuid 字符串、
# get_task_by_id / stop_crawl_task）保持不变；TaskService 负责持久化任务、
# 并发与取消，worker 在线程里承载原有的 asyncio 爬取协程。
CRAWL_TASK_KIND = "crawl"

_CRAWL_TO_TASK_STATUS = {
    CrawlStatus.PENDING: TaskStatus.PENDING,
    CrawlStatus.RUNNING: TaskStatus.RUNNING,
    CrawlStatus.COMPLETED: TaskStatus.SUCCEEDED,
    CrawlStatus.FAILED: TaskStatus.FAILED,
    CrawlStatus.STOPPED: TaskStatus.CANCELLED,
}


def history_file_missing(record: Optional[Dict[str, Any]]) -> bool:
    """P3.16：历史记录对应的本地文件是否缺失（纯函数，支持 ``~`` 路径）。

    空路径也视为缺失：有历史行却无文件时同样应全量重建并沿用该行。
    """
    if not record:
        return False
    path = str(record.get("file_path") or "").strip()
    return not path or not os.path.exists(os.path.expanduser(path))


def full_crawl_history_fields(
    *,
    actual_title: str,
    file_path: str,
    all_chapters: List[Dict[str, Any]],
    content_hash: str,
    file_size: int,
) -> Dict[str, Any]:
    """P3.16：全量保存时「新增」与「重建更新」共用的字段（纯函数、单一真源）。"""
    chapter_count = len(all_chapters)
    return {
        "novel_title": actual_title,
        "file_path": file_path,
        "book_type": "多章节" if chapter_count > 1 else "短篇",
        "chapter_count": chapter_count,
        "last_chapter_index": chapter_count - 1 if chapter_count else -1,
        "last_chapter_title": all_chapters[-1].get("title", "") if chapter_count else "",
        "last_chapter_url": all_chapters[-1].get("url", "") if chapter_count else "",
        "content_hash": content_hash,
        "serial_mode": chapter_count > 1,
        "file_size": int(file_size or 0),
    }


def crawl_concurrency_key(site_id: int) -> str:
    """每站并发键（纯函数）；同站任务共用一把 key 信号量。"""
    return f"crawl:{int(site_id)}"


def crawl_task_payload(task: CrawlTask) -> Dict[str, Any]:
    """CrawlTask → 可序列化的 TaskJob payload（纯函数）。"""
    return {
        "crawl_task_id": task.task_id,
        "site_id": int(task.site_id),
        "novel_ids": list(task.novel_ids),
        "proxy_config": dict(task.proxy_config or {}),
        "parser_override": task.parser_override,
        "force": bool(task.force),
        "source": task.source,
        "batch_retry": task.source == CRAWL_SOURCE_BATCH_RETRY,
    }


def crawl_progress_ratio(task: CrawlTask) -> float:
    """整数进度 → 0.0–1.0 比例（纯函数）。"""
    total = int(task.total or 0)
    if total <= 0:
        return 0.0
    return min(1.0, max(0.0, float(task.progress or 0) / float(total)))


def map_crawl_status(status: CrawlStatus) -> TaskStatus:
    """CrawlStatus → TaskStatus（纯函数；两套枚举不直接互换）。"""
    return _CRAWL_TO_TASK_STATUS.get(status, TaskStatus.RUNNING)


# ---------------------------------------------------------------------------
# N3 / P3.10：章级细粒度进度（纯函数 + 可复用聚合器）
# ---------------------------------------------------------------------------
def chapter_speed(done: int, elapsed_seconds: float) -> float:
    """章/秒（纯函数）；无进度或计时未开始时为 0。"""
    if done <= 0 or elapsed_seconds <= 0:
        return 0.0
    return float(done) / float(elapsed_seconds)


def chapter_eta_seconds(done: int, total: int, speed: float) -> Optional[float]:
    """剩余章节预计秒数（纯函数）；总数未知、已完成或速度为零时返回 None。"""
    if total <= 0 or done >= total or speed <= 0:
        return None
    return (float(total) - float(done)) / float(speed)


def format_duration(seconds: Optional[float]) -> str:
    """秒 → 语言无关的 ``h:mm:ss`` / ``m:ss`` 文本（纯函数）。"""
    if seconds is None or seconds < 0:
        return "—"
    total = int(round(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def format_crawl_status(task: CrawlTask, translate: Callable[..., str]) -> str:
    """爬取状态文案（纯函数 + 注入翻译器）；无章级数据时回退书籍级 i/n。"""
    book = f"({int(task.progress or 0)}/{int(task.total or 0)}): {task.current_novel_id or ''}".strip()
    parts = [f"{translate('crawler.crawling')} {book}".strip()]
    done = int(getattr(task, "current_chapter", 0) or 0)
    total = int(getattr(task, "chapter_total", 0) or 0)
    if done > 0:
        if total > 0:
            parts.append(translate('crawler.chapter_progress', done=min(done, total), total=total))
            # 总数未知时标题多为「第 N 章/页」，与数字段重复，故仅在已知总数时补充
            title = (getattr(task, "chapter_title", "") or "").strip()
            if title:
                parts.append(title)
        else:
            parts.append(translate('crawler.chapter_progress_unknown', done=done))
        speed = float(getattr(task, "speed", 0) or 0)
        if speed > 0:
            parts.append(translate('crawler.chapter_speed', speed=f"{speed:.2f}"))
        parts.append(translate(
            'crawler.chapter_eta',
            eta=format_duration(chapter_eta_seconds(done, total, speed)),
        ))
    return " · ".join(parts)


class ChapterProgressReporter:
    """章级进度聚合器：解析线程回调 → CrawlTask 字段 → 统一状态广播。

    可直接作为 ``chapter_progress_callback(done, total, title)`` 使用；
    parser 只需上报原始计数，速度/ETA/文案由这里与纯函数单点计算。
    """

    def __init__(self, manager: "CrawlerManager", task_id: str, *,
                 clock: Callable[[], float] = time.monotonic):
        self._manager = manager
        self._task_id = task_id
        self._clock = clock
        self._lock = threading.Lock()
        self._started_at: Optional[float] = None
        self._done = 0

    def begin_novel(self) -> None:
        """换书时清空章级字段与计时；沿用调用方原有的状态广播。"""
        with self._lock:
            self._started_at = None
            self._done = 0
        task = self._manager.get_task_by_id(self._task_id)
        if task is not None:
            self._apply(task, 0, 0, "", 0.0)

    def __call__(self, done: int, total: int = 0, title: str = "") -> None:
        """``chapter_progress_callback`` 协议实现（线程安全、不抛异常给 parser）。"""
        try:
            reported = max(0, int(done or 0))
            chapter_total = max(0, int(total or 0))
        except (TypeError, ValueError):
            return
        with self._lock:
            if reported <= 0:
                self._started_at = None
                self._done = 0
            else:
                if self._started_at is None:
                    self._started_at = self._clock()
                if chapter_total > 0:
                    reported = min(reported, chapter_total)
                self._done = max(self._done, reported)
            elapsed = 0.0 if self._started_at is None else max(0.0, self._clock() - self._started_at)
            speed = chapter_speed(self._done, elapsed)
            task = self._manager.get_task_by_id(self._task_id)
            if task is None:
                return
            self._apply(task, self._done, chapter_total, title or "", speed)
        self._manager._notify_status_change(self._task_id)

    @staticmethod
    def _apply(task: CrawlTask, done: int, total: int, title: str, speed: float) -> None:
        task.current_chapter = done
        task.chapter_total = total
        task.chapter_title = title
        task.speed = speed


class CrawlTaskWorker:
    """``TaskWorker`` 实现：在 TaskService 的线程里跑原 asyncio 爬取协程。"""

    def __init__(self, manager: "CrawlerManager", crawl_task_id: str,
                 ready: threading.Event):
        self._manager = manager
        self._crawl_task_id = crawl_task_id
        self._ready = ready
        self._context: Optional[Any] = None

    def __call__(self, context: Any) -> None:
        # submit() 会立刻起线程；等桥接层写好 id 映射再跑，避免丢进度上报。
        self._context = context
        self._ready.wait(timeout=10.0)
        asyncio.run(self._run())

    def checkpoint(self) -> None:
        """P3.9：供爬取循环在每本小说之间调用的协作式暂停检查点。"""
        context = self._context
        if context is not None:
            context.checkpoint()

    async def _run(self) -> None:
        await self._manager._run_crawl_task(self._crawl_task_id)
        task = self._manager.get_task_by_id(self._crawl_task_id)
        if task is None:
            return
        if task.status == CrawlStatus.FAILED:
            raise TaskError(
                ErrorCode.UNEXPECTED.value,
                task.error_message or "爬取任务失败",
                False,
            )
        if task.status == CrawlStatus.STOPPED:
            # 让任务中心显示 cancelled，而不是 worker 自然返回后的 succeeded
            self._manager.crawl_bridge.cancel(self._crawl_task_id)


class CrawlTaskBridge:
    """CrawlerManager ↔ TaskService 桥：登记任务、上报进度、转发取消。"""

    def __init__(self, task_service: Any):
        self.task_service = task_service
        self._job_ids: Dict[str, str] = {}
        self._workers: Dict[str, CrawlTaskWorker] = {}
        self._lock = threading.Lock()

    def start(self, task: CrawlTask, manager: "CrawlerManager", *,
              concurrency_key: Optional[str] = None) -> str:
        ready = threading.Event()
        worker = CrawlTaskWorker(manager, task.task_id, ready)
        job = self.task_service.submit(
            CRAWL_TASK_KIND, crawl_task_payload(task), worker,
            concurrency_key=concurrency_key,
        )
        with self._lock:
            self._job_ids[task.task_id] = job.id
            self._workers[task.task_id] = worker
        ready.set()
        return job.id

    def job_id(self, crawl_task_id: str) -> Optional[str]:
        with self._lock:
            return self._job_ids.get(crawl_task_id)

    def checkpoint(self, crawl_task_id: str) -> None:
        """P3.9：把 TaskContext 的暂停检查点暴露给爬取循环。"""
        with self._lock:
            worker = self._workers.get(crawl_task_id)
        if worker is not None:
            worker.checkpoint()

    def report(self, task: CrawlTask) -> None:
        """把一次状态变化映射为进度上报；终态由 TaskService._run 落库。"""
        job_id = self.job_id(task.task_id)
        if job_id:
            status = map_crawl_status(task.status)
            message = f"{status.value} {task.current_novel_id or ''}".strip()
            if int(getattr(task, "current_chapter", 0) or 0) > 0:
                message = f"{message} | {task.current_chapter}/{task.chapter_total}ch"
            self.task_service.update_progress(
                job_id,
                crawl_progress_ratio(task),
                message=message,
            )

    def cancel(self, crawl_task_id: str) -> None:
        job_id = self.job_id(crawl_task_id)
        if job_id:
            self.task_service.cancel(job_id)


class CrawlerManager:
    """后台爬取管理器"""
    
    _instance = None
    
    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance
    
    def __init__(self):
        if not self._initialized:
            self._tasks: Dict[str, CrawlTask] = {}
            self._running_tasks: Dict[str, asyncio.Task] = {}
            self._status_callbacks: List[Callable] = []
            self._notification_callbacks: List[Callable] = []
            # P3.10：每个爬取任务一个章级进度聚合器，任务结束即清理
            self._chapter_reporters: Dict[str, ChapterProgressReporter] = {}
            # 一键爬取任务的专用回调：与页面 UI 回调隔离，避免后台任务串改页面状态
            self._one_click_status_callbacks: List[Callable] = []
            self._one_click_notification_callbacks: List[Callable] = []
            self._lock = threading.Lock()
            # P3.13：失败分类规则可注入，缺省与 DB 层共用同一默认实例
            self._error_classifier: CrawlErrorClassifier = DEFAULT_CRAWL_ERROR_CLASSIFIER
            # P3.7：TaskService 可注入（缺省懒加载单例），桥接层随 service 重建
            self._task_service: Optional[Any] = None
            self._crawl_bridge: Optional[CrawlTaskBridge] = None
            self._initialized = True
    
    def set_error_classifier(self, classifier: CrawlErrorClassifier) -> None:
        """注入失败错误码分类器（P3.13，便于测试与规则替换）。"""
        self._error_classifier = classifier

    @property
    def error_classifier(self) -> CrawlErrorClassifier:
        return self._error_classifier

    def set_task_service(self, task_service: Any) -> None:
        """注入 TaskService（P3.7，便于测试与复用）；同时重建桥接层。"""
        self._task_service = task_service
        self._crawl_bridge = CrawlTaskBridge(task_service)

    @property
    def task_service(self) -> Any:
        """缺省懒加载全局单例，避免模块导入时就构造真实 DB。"""
        if self._task_service is None:
            from src.core.task_service import TaskService
            self._task_service = TaskService.get_instance()
        return self._task_service

    @property
    def crawl_bridge(self) -> CrawlTaskBridge:
        if self._crawl_bridge is None:
            self._crawl_bridge = CrawlTaskBridge(self.task_service)
        return self._crawl_bridge

    def register_status_callback(self, callback: Callable) -> None:
        """注册状态回调函数"""
        with self._lock:
            if callback not in self._status_callbacks:
                self._status_callbacks.append(callback)
    
    def unregister_status_callback(self, callback: Callable) -> None:
        """注销状态回调函数"""
        with self._lock:
            if callback in self._status_callbacks:
                self._status_callbacks.remove(callback)
    
    def register_notification_callback(self, callback: Callable) -> None:
        """注册通知回调函数"""
        with self._lock:
            if callback not in self._notification_callbacks:
                self._notification_callbacks.append(callback)
    
    def unregister_notification_callback(self, callback: Callable) -> None:
        """注销通知回调函数"""
        with self._lock:
            if callback in self._notification_callbacks:
                self._notification_callbacks.remove(callback)

    def register_one_click_status_callback(self, callback: Callable) -> None:
        """注册「一键爬取」任务专用的状态回调"""
        with self._lock:
            if callback not in self._one_click_status_callbacks:
                self._one_click_status_callbacks.append(callback)

    def unregister_one_click_status_callback(self, callback: Callable) -> None:
        """注销「一键爬取」任务专用的状态回调"""
        with self._lock:
            if callback in self._one_click_status_callbacks:
                self._one_click_status_callbacks.remove(callback)

    def register_one_click_notification_callback(self, callback: Callable) -> None:
        """注册「一键爬取」任务专用的成功通知回调"""
        with self._lock:
            if callback not in self._one_click_notification_callbacks:
                self._one_click_notification_callbacks.append(callback)

    def unregister_one_click_notification_callback(self, callback: Callable) -> None:
        """注销「一键爬取」任务专用的成功通知回调"""
        with self._lock:
            if callback in self._one_click_notification_callbacks:
                self._one_click_notification_callbacks.remove(callback)

    def _notify_status_change(self, task_id: str) -> None:
        """通知状态变化（一键爬取任务只通知其专用回调，不干扰页面 UI）"""
        task = self._tasks.get(task_id)
        if task:
            # P3.7：把状态/进度同步到任务中心的数据源；桥接异常不得影响爬取与旧回调
            try:
                self.crawl_bridge.report(task)
            except Exception as e:
                logger.debug(f"同步任务中心进度失败: {e}")
            with self._lock:
                callbacks = list(
                    getattr(self, "_one_click_status_callbacks", [])
                    if getattr(task, "source", CRAWL_SOURCE_MANUAL) == CRAWL_SOURCE_ONE_CLICK
                    else self._status_callbacks
                )
            for callback in callbacks:
                try:
                    callback(task_id, task)
                except Exception as e:
                    logger.error(f"状态回调执行失败: {e}")
    
    def _notify_crawl_success(self, task_id: str, novel_id: str, novel_title: str, already_exists: bool = False, file_path: str = '') -> None:
        """通知爬取成功
        
        Args:
            task_id: 任务ID
            novel_id: 小说ID
            novel_title: 小说标题
            already_exists: 是否文件已存在
            file_path: 小说文件完整路径（若存在），用于各界面直接将书加入表格，
                       避免依赖事后查询 crawl_history（尤其是 already_exists=True
                       或非连载模式跳过增量爬取时，crawl_history 可能未被更新）。
        """
        task = self._tasks.get(task_id)
        is_one_click = bool(task and getattr(task, "source", CRAWL_SOURCE_MANUAL) == CRAWL_SOURCE_ONE_CLICK)
        with self._lock:
            callbacks = list(
                getattr(self, "_one_click_notification_callbacks", []) if is_one_click else self._notification_callbacks
            )
        for callback in callbacks:
            try:
                callback(task_id, novel_id, novel_title, already_exists, file_path)
            except Exception as e:
                logger.error(f"成功通知回调执行失败: {e}")
    
    def get_active_tasks(self) -> List[CrawlTask]:
        """获取活跃的爬取任务"""
        with self._lock:
            return [task for task in self._tasks.values() if task.status in [CrawlStatus.RUNNING, CrawlStatus.PENDING]]
    
    def get_task_by_id(self, task_id: str) -> Optional[CrawlTask]:
        """根据任务ID获取任务"""
        return self._tasks.get(task_id)
    
    def start_crawl_task(self, site_id: int, novel_ids: List[str], proxy_config: Dict[str, Any], parser_override: Optional[str] = None, force: bool = False, source: str = CRAWL_SOURCE_MANUAL) -> str:
        """开始新的爬取任务

        Args:
            site_id: 网站ID
            novel_ids: 小说ID列表
            proxy_config: 代理配置
            parser_override: 临时覆盖的解析器名称（可选，不写入数据库）
            force: 是否强制爬取（跳过连续失败次数限制，用于手动重试）
            source: 任务来源（manual/one_click），one_click 不向页面 UI 广播通知
        """
        import uuid
        
        task_id = str(uuid.uuid4())
        
        task = CrawlTask(
            task_id=task_id,
            site_id=site_id,
            novel_ids=novel_ids,
            proxy_config=proxy_config,
            status=CrawlStatus.PENDING,
            total=len(novel_ids),
            parser_override=parser_override,
            force=force,
            source=source
        )
        
        with self._lock:
            self._tasks[task_id] = task
        
        # N3 / P3.7：登记为 TaskService 的 crawl 任务，由 worker 在线程里承载
        # 原 asyncio 协程；返回给 UI 的仍是原 uuid，旧回调与状态契约不变。
        try:
            self.crawl_bridge.start(
                task, self, concurrency_key=crawl_concurrency_key(site_id)
            )
        except Exception as e:
            # 任务中心不可用时不能让爬取整体失败；此时 submit 尚未启动 worker，
            # 回退到原有的事件循环执行路径，不会出现双重执行。
            logger.error(f"登记 TaskService 任务失败，回退 asyncio 执行: {e}")
            asyncio.create_task(self._run_crawl_task(task_id))
        
        return task_id
    
    async def _run_crawl_task(self, task_id: str) -> None:
        """运行爬取任务"""
        task = self._tasks.get(task_id)
        if not task:
            return
        
        # 检查任务是否已经被停止
        if task.status == CrawlStatus.STOPPED:
            return
        
        # 更新任务状态为运行中
        task.status = CrawlStatus.RUNNING
        task.start_time = datetime.now()
        self._notify_status_change(task_id)

        # P3.11：代理连通性探测放到后台 worker 线程（to_thread 再让出事件循环），
        # UI 线程不再被同步 requests 阻塞；断网按 4s 预算快速失败。
        proxy_config = dict(task.proxy_config or {})
        if proxy_config.get("enabled") and proxy_config.get("proxy_url"):
            from src.utils.network_checker import check_proxy
            try:
                probe = await asyncio.to_thread(check_proxy, proxy_config)
            except Exception as e:
                probe = None
                logger.warning(f"代理探测异常: {e}")
            if probe is None or not probe.ok:
                task.status = CrawlStatus.FAILED
                task.end_time = datetime.now()
                task.error_message = get_global_i18n().t(
                    "crawler.proxy_error_url",
                    proxy_url=proxy_config.get("proxy_url", ""),
                )
                self._notify_status_change(task_id)
                return
        
        try:
            # 导入相关模块
            from src.core.database_manager import DatabaseManager
            from src.spiders import create_parser
            
            # 创建数据库管理器实例
            db_manager = DatabaseManager()
            
            # 获取网站信息
            novel_site = db_manager.get_novel_site_by_id(task.site_id)
            if not novel_site:
                task.status = CrawlStatus.FAILED
                task.error_message = get_global_i18n().t('common.site_not_found')
                self._notify_status_change(task_id)
                return
            
            # P3.13：站点被标记为异常时不再发起爬取，并为每个目标书籍落一条
            # SITE_DISABLED 失败历史（DB 层无法从 novel_sites.status 推断该码）。
            site_status = novel_site.get('status', '正常')
            if self.error_classifier.is_site_disabled(site_status):
                reason = f"站点已禁用（状态：{site_status}）"
                logger.warning(f"爬取任务跳过禁用站点: site_id={task.site_id}, {reason}")
                for novel_id in task.novel_ids:
                    db_manager.add_crawl_history(
                        site_id=task.site_id,
                        novel_id=novel_id,
                        novel_title=novel_id,
                        status="failed",
                        file_path="",
                        error_message=reason,
                        error_code=ErrorCode.SITE_DISABLED.value,
                    )
                task.status = CrawlStatus.FAILED
                task.failed_count = len(task.novel_ids)
                task.end_time = datetime.now()
                task.error_message = reason
                self._notify_status_change(task_id)
                return

            # 获取解析器名称（优先使用临时覆盖的解析器，否则使用网站默认解析器）
            parser_name = task.parser_override or novel_site.get('parser')
            logger.info(
                f"爬取任务解析器选定: parser_name={parser_name!r}, "
                f"parser_override={task.parser_override!r}, "
                f"site_default={novel_site.get('parser')!r}"
            )
            if not parser_name:
                task.status = CrawlStatus.FAILED
                task.error_message = get_global_i18n().t('crawler.no_parser')
                self._notify_status_change(task_id)
                return
            
            # 创建解析器
            parser = create_parser(parser_name, task.proxy_config, novel_site.get('name'),
                                  novel_site.get('url'), site=novel_site)
            if not parser:
                task.status = CrawlStatus.FAILED
                task.error_message = f"{get_global_i18n().t('crawler.parser_not_found')}: {parser_name}"
                self._notify_status_change(task_id)
                return
            
            # P3.10：注入章级进度回调，聚合器统一写 CrawlTask 并广播状态；
            # 旧 parser 没有该扩展点时保持原样，UI 自然回退书籍级 i/n。
            reporter = ChapterProgressReporter(self, task_id)
            with self._lock:
                self._chapter_reporters[task_id] = reporter
            if hasattr(parser, "set_chapter_progress_callback"):
                parser.set_chapter_progress_callback(reporter)

            # 书架实例在整轮爬取中复用：Bookshelf() 构造会初始化数据库并
            # 全量加载所有书籍与阅读信息，逐本重建会让书库越大越慢。
            bookshelf = None

            # 爬取每个小说
            for i, novel_id in enumerate(task.novel_ids):
                # 检查是否应该停止
                if task.status == CrawlStatus.STOPPED:
                    break

                # P3.9：每本小说之间的协作式暂停检查点。放在循环开头保证
                # 「暂停后当前小说完成即停」，不会开始下一本；to_thread 避免
                # 暂停等待阻塞该 worker 线程的事件循环。
                try:
                    await asyncio.to_thread(self.crawl_bridge.checkpoint, task_id)
                except TaskCancelled:
                    task.status = CrawlStatus.STOPPED
                    break
                
                # P3.14：指数退避。attempt / next_retry_at 由 DB 单点持久化，
                # 所有爬取入口（UI、一键爬取、批量重试）共用同一策略；
                # force=True 绕过次数上限与退避时间，用于手动重试。
                if not task.force:
                    retry_state = db_manager.get_crawl_retry_state(task.site_id, novel_id)
                    attempt = int(retry_state.get("attempt", 0))
                    next_retry_at = retry_state.get("next_retry_at")
                    policy = db_manager.retry_policy
                    if attempt >= policy.max_attempts:
                        logger.info(
                            f"跳过小说 {novel_id}，连续失败 {attempt} 次已达重试上限"
                        )
                        task.failed_count += 1
                        # 不再写「已跳过」占位记录：它会把连续失败计数重置，
                        # 正是原固定 3 次跳过无法阻止无限重试的根因。
                        continue
                    if not policy.should_retry(attempt, next_retry_at, now=datetime.now()):
                        logger.info(
                            f"跳过小说 {novel_id}，退避中，下次可重试时间 {next_retry_at}"
                        )
                        task.failed_count += 1
                        continue

                # 更新当前爬取状态
                task.current_novel_id = novel_id
                task.progress = i + 1
                # P3.10：换书时清空上一本的章级进度与计时，避免速度/ETA 串书
                reporter.begin_novel()
                if hasattr(parser, "set_chapter_progress_context"):
                    parser.set_chapter_progress_context(total=0, title="")
                self._notify_status_change(task_id)
                
                try:
                    # 重置解析器的章节计数器，防止跨书籍计数延续
                    if hasattr(parser, 'chapter_count'):
                        parser.chapter_count = 0
                    
                    # 获取存储文件夹（为空时回退到配置中的书籍库目录，确保以配置路径为唯一基准）
                    storage_folder = novel_site.get('storage_folder') or ''
                    if not storage_folder.strip():
                        try:
                            from src.config.config_manager import ConfigManager
                            storage_folder = ConfigManager.get_instance().get_config().get("paths", {}).get("library", "")
                        except Exception:
                            storage_folder = "novels"
                    
                    # 直接使用增量爬取方法，不预先解析
                    # 让 _incremental_crawl 内部判断是否需要增量爬取
                    result = await self._incremental_crawl(
                        parser=parser,
                        novel_id=novel_id,
                        site_id=task.site_id,
                        novel_title=f"书籍ID: {novel_id}",  # 使用占位标题，会在增量爬取中获取真实标题
                        storage_folder=storage_folder,
                        parse_result=None  # 传入None，让增量爬取逻辑生效
                    )
                    
                    # 假设解析器成功执行时返回的结果就是成功的
                    # 如果解析器抛出异常，_incremental_crawl 会返回 {'success': False, ...}
                    if 'success' in result and not result['success']:
                        # 解析器明确返回失败
                        task.failed_count += 1
                        
                        # 检查是否已有成功的记录，避免覆盖原有记录
                        existing_record = db_manager.get_last_successful_crawl(task.site_id, novel_id)
                        if not existing_record:
                            # 只有在没有成功记录时才创建失败记录
                            # 避免覆盖原有的连载模式记录为错误的短篇记录
                            db_manager.add_crawl_history(
                                site_id=task.site_id,
                                novel_id=novel_id,
                                novel_title=novel_id,
                                status="failed",
                                file_path="",
                                error_message=result.get('error_message', get_global_i18n().t('crawler.unknown_error')),
                                error_code=self.error_classifier.resolve(
                                    result.get('error_code'), error=result,
                                ),
                            )
                    else:
                        # 解析器成功返回小说内容
                        task.success_count += 1
                        
                        # 检查是否是新爬取或更新
                        already_exists = result.get('already_exists', False)
                        file_path = result.get('file_path', '')
                        
                        if file_path and not already_exists and result.get('new_chapters', 0) > 0:
                            # 新爬取或有新章节更新，将书籍添加到书库
                            try:
                                from src.core.bookshelf import Bookshelf
                                if bookshelf is None:
                                    bookshelf = Bookshelf()
                                
                                # 合并网站标签和解析器返回的标签
                                site_tags = novel_site.get('tags', '')
                                result_tags = result.get('tags', '')
                                
                                # 合并标签逻辑：如果有网站标签，则添加到书籍标签中
                                if site_tags:
                                    if result_tags:
                                        combined_tags = f"{result_tags},{site_tags}"
                                    else:
                                        combined_tags = site_tags
                                else:
                                    combined_tags = result_tags
                                
                                # 使用合并后的标签添加书籍
                                book = bookshelf.add_book(file_path, result['title'], result.get('author', ''), combined_tags)
                                
                                logger.info(f"小说已添加到书库: {result['title']}, 作者: {result.get('author', '')}, 标签: {combined_tags}")
                            except Exception as e:
                                logger.error(f"添加到书库失败: {e}")
                        
                        # 发送成功通知
                        new_chapters = result.get('new_chapters', 0)
                        duplicate_count = result.get('duplicate_count', 0)
                        message = result.get('message', '')
                        
                        if new_chapters > 0:
                            logger.info(f"爬取成功: {result['title']}, 新增 {new_chapters} 章, 跳过 {duplicate_count} 章")
                        elif duplicate_count > 0:
                            logger.info(f"爬取成功: {result['title']}, 跳过 {duplicate_count} 个重复章节")
                        
                        self._notify_crawl_success(task_id, novel_id, result['title'], already_exists=already_exists, file_path=result.get('file_path', ''))
                        
                except Exception as e:
                    task.failed_count += 1
                    logger.error(f"爬取小说 {novel_id} 时发生异常: {e}")
                    
                    # 保存异常记录
                    db_manager.add_crawl_history(
                        site_id=task.site_id,
                        novel_id=novel_id,
                        novel_title=novel_id,
                        status="failed",
                        file_path="",
                        error_message=str(e),
                        error_code=self.error_classifier.resolve(error=e),
                    )
            
            # 更新任务状态
            if task.status != CrawlStatus.STOPPED:
                task.status = CrawlStatus.COMPLETED
                task.end_time = datetime.now()
                
        except Exception as e:
            logger.error(f"爬取任务执行失败: {e}")
            task.status = CrawlStatus.FAILED
            task.error_message = str(e)
        
        finally:
            # 清理任务
            with self._lock:
                if task_id in self._running_tasks:
                    del self._running_tasks[task_id]
                self._chapter_reporters.pop(task_id, None)
            
            # 发送最终状态通知
            self._notify_status_change(task_id)
    
    async def _async_parse_novel_detail(self, parser, novel_id: str) -> Dict[str, Any]:
        """异步解析小说详情"""
        try:
            # 使用线程池执行同步的解析方法
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(None, parser.parse_novel_detail, novel_id)
            return result
        except Exception as e:
            logger.error(f"解析小说详情失败: {e}")
            return {
                'success': False,
                'error_message': str(e)
            }
    
    async def _crawl_from_last_chapter(self, parser, novel_id: str, last_chapter_url: str, novel_title: str = None) -> Dict[str, Any]:
        """
        从最后一章URL开始爬取新章节（当解析器不支持增量爬取时使用）
        
        Args:
            parser: 解析器实例
            novel_id: 小说ID
            last_chapter_url: 最后一章的URL
            novel_title: 小说标题（可选）
            
        Returns:
            爬取结果
        """
        import asyncio
        from src.utils.logger import get_logger
        logger = get_logger(__name__)
        
        if not last_chapter_url:
            logger.warning("没有last_chapter_url，回退到常规爬取模式")
            return await self._async_parse_novel_detail(parser, novel_id)
        
        try:
            # 检查解析器是否有 _get_all_content_pages 方法
            if not hasattr(parser, '_get_all_content_pages'):
                logger.warning("解析器不支持 _get_all_content_pages 方法，回退到常规爬取模式")
                return await self._async_parse_novel_detail(parser, novel_id)
            
            # 构建完整的内容页面URL
            if last_chapter_url.startswith('/'):
                full_start_url = f"{parser.base_url}{last_chapter_url}"
            elif not last_chapter_url.startswith('http'):
                full_start_url = f"{parser.base_url}/{last_chapter_url}"
            else:
                full_start_url = last_chapter_url
            
            logger.info(f"从最后一章URL开始爬取: {full_start_url}")
            
            # 创建小说内容结构
            novel_content = {
                'title': novel_title or f"书籍ID: {novel_id}",
                'author': parser.novel_site_name,
                'novel_id': novel_id,
                'url': parser.get_novel_url(novel_id) if hasattr(parser, 'get_novel_url') else '',
                'chapters': []
            }
            
            # 使用线程池执行同步的 _get_all_content_pages 方法
            loop = asyncio.get_event_loop()
            await loop.run_in_executor(None, parser._get_all_content_pages, full_start_url, novel_content)
            
            logger.info(f"从最后一章URL爬取成功，获取到 {len(novel_content['chapters'])} 个章节")
            
            return {
                'success': True,
                'title': novel_content['title'],
                'author': novel_content.get('author', parser.novel_site_name),
                'chapters': novel_content['chapters']
            }
            
        except Exception as e:
            logger.warning(f"从最后一章URL爬取失败: {e}，回退到常规爬取模式")
            return await self._async_parse_novel_detail(parser, novel_id)
    
    async def _incremental_crawl(self, parser, novel_id: str, site_id: int, novel_title: str, storage_folder: str, parse_result: Dict[str, Any] = None) -> Dict[str, Any]:
        """
        增量爬取：只爬取新章节，追加到已有文件
        
        Args:
            parser: 解析器实例
            novel_id: 小说ID
            site_id: 网站ID
            novel_title: 小说标题
            storage_folder: 存储文件夹
            parse_result: 可选，已解析的结果（避免重复解析）
        
        Returns:
            爬取结果
        """
        from src.core.database_manager import DatabaseManager
        from src.utils.file_helpers import (
            read_text_file, write_text_file, append_chapters_to_file,
            calculate_file_hash, calculate_content_hash
        )
        import os
        
        db_manager = DatabaseManager()
        
        # 1. 检查历史记录
        last_successful = db_manager.get_last_successful_crawl(site_id, novel_id)
        
        # P3.16：历史记录存在但本地文件缺失时按「首次爬取」全量重建，
        # 只是沿用同一 (site_id, novel_id) 历史行，不新增重复键。
        file_missing = history_file_missing(last_successful)

        # 2. 获取最后一章的URL
        last_chapter_url = None
        start_index = 0
        
        if file_missing:
            logger.info(f"历史文件缺失，按首次爬取全量重建（沿用原历史记录）: {novel_id}")
        elif last_successful and last_successful.get('serial_mode'):
            # 从 crawl_history 表获取最后一章的URL
            last_chapter_url = last_successful.get('last_chapter_url', '')
            start_index = last_successful.get('last_chapter_index', -1) + 1
            
            logger.info(f"最后一章URL: {last_chapter_url}，从第 {start_index + 1} 章开始爬取")
        elif last_successful and not last_successful.get('serial_mode'):
            # 非连载模式，不需要增量爬取
            logger.info(f"该书为非连载模式（{last_successful.get('book_type', '未知')}），跳过增量爬取")
            return {
                'success': True,
                'title': last_successful.get('novel_title', novel_title),
                'author': last_successful.get('author', parser.novel_site_name),
                'message': '非连载模式，无需更新',
                'new_chapters': 0,
                'already_exists': True,
                'file_path': last_successful.get('file_path', '')
            }
        
        # 3. 爬取所有章节（如果提供了parse_result则使用，否则重新解析）
        used_incremental_crawl = False  # 标记是否使用了增量爬取
        
        if parse_result is None:
            # 优先尝试增量爬取
            if last_chapter_url and hasattr(parser, 'parse_novel_detail_incremental'):
                try:
                    logger.info(f"使用增量爬取模式，从URL: {last_chapter_url} 开始")
                    # 增量爬取内部是同步网络 I/O（含逐章 time.sleep），必须在
                    # 线程池执行，否则会阻塞主事件循环导致整个 UI 卡死
                    loop = asyncio.get_running_loop()
                    result = await loop.run_in_executor(
                        None,
                        lambda: parser.parse_novel_detail_incremental(
                            novel_id=novel_id,
                            start_url=last_chapter_url,
                            title=last_successful.get('novel_title') if last_successful else None,
                            author=last_successful.get('author', '') if last_successful else None,
                            start_index=start_index
                        )
                    )
                    
                    used_incremental_crawl = True  # 标记使用了增量爬取
                    
                    # 检查是否成功爬取到新章节
                    if result and result.get('chapters'):
                        logger.info(f"增量爬取成功，获取到 {len(result['chapters'])} 个新章节")
                    else:
                        logger.info("增量爬取没有找到新章节")
                        return {
                            'success': True,
                            'title': last_successful.get('novel_title', novel_title),
                            'author': last_successful.get('author', parser.novel_site_name),
                            'message': '没有新章节需要更新',
                            'new_chapters': 0,
                            'already_exists': True
                        }
                except NotImplementedError:
                    logger.info("解析器不支持增量爬取，尝试从最后一章URL开始爬取")
                    result = await self._crawl_from_last_chapter(parser, novel_id, last_chapter_url, last_successful.get('novel_title'))
                    used_incremental_crawl = True  # 标记使用了增量爬取（通过最后一章URL）
                except Exception as e:
                    logger.warning(f"增量爬取失败: {e}，尝试从最后一章URL开始爬取")
                    result = await self._crawl_from_last_chapter(parser, novel_id, last_chapter_url, last_successful.get('novel_title'))
                    used_incremental_crawl = True  # 标记使用了增量爬取（通过最后一章URL）
            else:
                result = await self._async_parse_novel_detail(parser, novel_id)
                
            if 'success' in result and not result['success']:
                return result
        else:
            result = parse_result
        
        # 更新标题（从解析结果中获取）
        actual_title = result.get('title', novel_title)
        
        all_chapters = result.get('chapters', [])
        
        # 4. 保存策略
        duplicate_count = 0  # 默认值，后续可能被覆盖
        if all_chapters:
            if last_successful and not file_missing:
                if used_incremental_crawl:
                    # 增量爬取模式：读取已有文件，按章节标题去重后仅追加真正的新章节
                    old_content = read_text_file(last_successful['file_path'])
                    # 已追加章节由 append_chapters_to_file 写入「# 标题」分隔块
                    existing_titles = {
                        re.sub(r'\s+', ' ', m.group(1).strip())
                        for m in re.finditer(r'^#\s+(.+?)\s*$', old_content, re.MULTILINE)
                    }
                    fresh_chapters = []
                    seen_titles = set(existing_titles)
                    for chapter in all_chapters:
                        title_key = re.sub(r'\s+', ' ', str(chapter.get('title') or '').strip())
                        if title_key and title_key in seen_titles:
                            duplicate_count += 1
                            continue
                        if title_key:
                            seen_titles.add(title_key)
                        fresh_chapters.append(chapter)
                    all_chapters = fresh_chapters
                    if not all_chapters:
                        logger.info(
                            f"增量爬取没有新章节（跳过 {duplicate_count} 个已存在章节）"
                        )
                        return {
                            'success': True,
                            'title': last_successful.get('novel_title', novel_title),
                            'message': '没有新章节需要更新',
                            'new_chapters': 0,
                            'duplicate_count': duplicate_count,
                            'already_exists': True,
                        }
                    new_content = append_chapters_to_file(old_content, all_chapters)
                    
                    # 保存文件
                    file_path = last_successful['file_path']
                    write_text_file(file_path, new_content)
                    
                    logger.info(f"增量爬取模式：追加 {len(all_chapters)} 个新章节（跳过 {duplicate_count} 个重复章节）")
                    
                    # 更新数据库记录
                    update_data = {
                        'file_path': file_path,
                        'chapter_count': last_successful.get('chapter_count', 0) + len(all_chapters),
                        'last_chapter_index': last_successful.get('chapter_count', 0) + len(all_chapters) - 1,
                        'last_chapter_title': all_chapters[-1].get('title', ''),
                        'last_chapter_url': all_chapters[-1].get('url', ''),
                        'content_hash': calculate_file_hash(file_path) if file_path else '',
                        'last_update_time': datetime.now().isoformat()
                    }
                    logger.info(f"更新最后一章: {update_data['last_chapter_title']} (索引: {update_data['last_chapter_index']})")
                else:
                    # 常规爬取模式：覆盖已有文件（返回的是完整章节列表）
                    # 注意：因为 last_successful 存在，必须使用已有文件路径，不能创建新文件
                    file_path = last_successful['file_path']
                    
                    # 将所有章节转换为文本格式
                    content_lines = []
                    for chapter in all_chapters:
                        title = chapter.get('title', '')
                        content = chapter.get('content', '')
                        content_lines.append(f"## {title}\n\n{content}\n")
                    
                    new_content = "\n".join(content_lines)
                    write_text_file(file_path, new_content)
                    
                    logger.info(f"常规爬取模式：覆盖已有文件 {file_path}，共 {len(all_chapters)} 个章节")
                    
                    # 更新数据库记录
                    update_data = {
                        'file_path': file_path,
                        'chapter_count': len(all_chapters),
                        'content_hash': calculate_file_hash(file_path) if file_path else '',
                        'last_update_time': datetime.now().isoformat()
                    }
                    # 保持原有的最后一章信息不变（因为无法确定哪些是真正的新章节）
                    logger.info(f"常规爬取模式，保持原有的最后一章信息不变: {last_successful.get('last_chapter_title', '')} (索引: {last_successful.get('last_chapter_index', -1)})")
                
                # 如果标题等于ID，修复为正确的标题
                if last_successful.get('novel_title') == novel_id:
                    logger.info(f"检测到错误标题（等于ID），自动修复: {novel_id} -> {actual_title}")
                    update_data['novel_title'] = actual_title
                
                db_manager.update_crawl_history_full(
                    last_successful['id'],
                    **update_data
                )
            else:
                # 首次爬取 / P3.16 文件缺失重建：保存完整文件
                storage_folder = os.path.expanduser(storage_folder)
                file_path = parser.save_to_file(result, storage_folder)
                file_size = 0
                try:
                    if file_path:
                        file_size = os.path.getsize(os.path.expanduser(file_path))
                except OSError:
                    file_size = 0

                fields = full_crawl_history_fields(
                    actual_title=actual_title,
                    file_path=file_path,
                    all_chapters=all_chapters,
                    content_hash=calculate_file_hash(file_path) if file_path else '',
                    file_size=file_size,
                )
                if last_successful:
                    # P3.16：沿用同一 (site_id, novel_id) 历史行，不新增重复键；
                    # 同时把 P3.13 / P3.14 的失败与退避状态归零。
                    rebuild_fields = dict(fields)
                    now_iso = datetime.now().isoformat()
                    rebuild_fields.update({
                        'status': 'success',
                        'error_message': '',
                        'error_code': '',
                        'attempt': 0,
                        'next_retry_at': None,
                        'last_update_time': now_iso,
                        'first_crawl_time': last_successful.get('first_crawl_time') or now_iso,
                    })
                    db_manager.update_crawl_history_full(
                        last_successful['id'], **rebuild_fields
                    )
                    logger.info(
                        f"历史文件缺失，已重建 {len(all_chapters)} 个章节并沿用历史记录 "
                        f"id={last_successful['id']}"
                    )
                else:
                    db_manager.add_crawl_history(
                        site_id=site_id,
                        novel_id=novel_id,
                        status='success',
                        error_message='',
                        **fields,
                    )
                    logger.info(f"首次爬取，保存 {len(all_chapters)} 个章节")
        else:
            # 没有新章节
            logger.info(f"没有新章节，跳过爬取（已跳过 {duplicate_count} 个重复章节）")
            return {
                'success': True,
                'title': novel_title,
                'message': '没有新章节需要更新',
                'new_chapters': 0,
                'duplicate_count': duplicate_count,
                'already_exists': True
            }
        
        # 反爬虫优化：添加延迟
        if len(all_chapters) > 5:
            import time
            delay = min(len(all_chapters) * 0.5, 10)  # 最多延迟10秒
            logger.info(f"爬取了 {len(all_chapters)} 个新章节，延迟 {delay} 秒")
            await asyncio.sleep(delay)
        
        return {
            'success': True,
            'title': result['title'],
            'author': result.get('author', parser.novel_site_name),  # 返回作者信息，优先使用解析结果中的作者，否则使用网站名称
            'file_path': file_path if 'file_path' in locals() else last_successful.get('file_path') if last_successful else '',
            'total_chapters': len(all_chapters) + (last_successful.get('chapter_count', 0) if last_successful else 0),
            'new_chapters': len(all_chapters),
            'duplicate_count': duplicate_count,
            'already_exists': bool(last_successful) or getattr(parser, '_last_save_collided', False)
        }
    
    def stop_crawl_task(self, task_id: str) -> bool:
        """停止爬取任务"""
        try:
            task = self._tasks.get(task_id)
            if not task:
                logger.warning(f"停止任务失败: 任务 {task_id} 不存在")
                return False
            
            if task.status in [CrawlStatus.COMPLETED, CrawlStatus.FAILED, CrawlStatus.STOPPED]:
                logger.info(f"停止任务: 任务 {task_id} 已处于最终状态 {task.status}")
                return False
            
            # 更新任务状态
            task.status = CrawlStatus.STOPPED
            task.end_time = datetime.now()
            
            # 取消异步任务
            running_task = self._running_tasks.get(task_id)
            if running_task:
                try:
                    running_task.cancel()
                    logger.info(f"已取消异步任务: {task_id}")
                except Exception as e:
                    logger.error(f"取消异步任务失败: {task_id}, 错误: {e}")
                
                with self._lock:
                    if task_id in self._running_tasks:
                        del self._running_tasks[task_id]
                        logger.info(f"已从运行任务列表中移除: {task_id}")
            else:
                logger.warning(f"停止任务: 任务 {task_id} 不在运行任务列表中")
            
            # P3.7：同步取消任务中心的 job（cancelled），旧状态回调语义不变
            try:
                self.crawl_bridge.cancel(task_id)
            except Exception as e:
                logger.debug(f"取消任务中心任务失败: {e}")

            # 发送状态变更通知
            self._notify_status_change(task_id)
            logger.info(f"成功停止任务: {task_id}")
            return True
            
        except Exception as e:
            logger.error(f"停止任务时发生异常: {task_id}, 错误: {e}")
            return False
    
    def get_crawl_summary(self) -> Dict[str, Any]:
        """获取爬取任务摘要"""
        with self._lock:
            active_tasks = self.get_active_tasks()
            completed_tasks = [task for task in self._tasks.values() if task.status == CrawlStatus.COMPLETED]
            
            return {
                'active_count': len(active_tasks),
                'completed_count': len(completed_tasks),
                'total_tasks': len(self._tasks),
                'active_tasks': active_tasks
            }