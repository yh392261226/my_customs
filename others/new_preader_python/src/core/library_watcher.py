"""书库目录监听 / 自动增量导入（N5 / P5.16）。

把「列目录快照 → 差集找新增 → 调用导入入口」拆成纯函数，再由
``LibraryFolderWatcher`` 选择 watchdog 事件或轮询线程触发 ``scan_once``；
导入入口可注入，默认由 ``Bookshelf.start_library_watcher`` 提供。
"""
from __future__ import annotations

import os
import threading
from typing import Any, Callable, Iterable, Optional, Sequence, Set, Tuple

from src.config.default_config import SUPPORTED_FORMATS
from src.utils.logger import get_logger

logger = get_logger(__name__)

Importer = Callable[[Sequence[str]], Any]


def snapshot_files(folders: Iterable[str],
                   formats: Iterable[str] = SUPPORTED_FORMATS) -> frozenset:
    """列出监听目录下所有受支持格式的绝对路径（纯函数，只读文件系统）。"""
    allowed = {str(ext).lower() for ext in formats}
    found: Set[str] = set()
    for folder in folders:
        root = os.path.abspath(os.path.expanduser(str(folder or "")))
        if not os.path.isdir(root):
            continue
        for current, _, files in os.walk(root):
            for name in files:
                if os.path.splitext(name)[1].lower() not in allowed:
                    continue
                found.add(os.path.abspath(os.path.join(current, name)))
    return frozenset(found)


def new_files_since(previous: Iterable[str], current: Iterable[str]) -> Tuple[str, ...]:
    """两次快照的差集（纯函数），返回稳定排序的新增路径。"""
    return tuple(sorted(set(current) - set(previous)))


class LibraryFolderWatcher:
    """监听目录新增文件并按批调用导入入口；watchdog 不可用时自动退回轮询。"""

    def __init__(
        self,
        folders: Iterable[str],
        importer: Importer,
        *,
        poll_interval: float = 5.0,
        formats: Iterable[str] = SUPPORTED_FORMATS,
        use_watchdog: bool = True,
        on_import: Optional[Callable[[Tuple[str, ...], Any], None]] = None,
    ) -> None:
        self.folders = tuple(str(f) for f in folders if str(f).strip())
        self.importer = importer
        self.poll_interval = max(0.1, float(poll_interval))
        self.formats = tuple(formats)
        self.use_watchdog = use_watchdog
        self.on_import = on_import
        self._snapshot: frozenset = frozenset()
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._observer: Any = None
        self.scans = 0
        self.imported_batches = 0
        self.last_new_files: Tuple[str, ...] = ()
        self.last_result: Any = None

    @property
    def running(self) -> bool:
        return self._thread is not None or self._observer is not None

    @property
    def backend(self) -> str:
        return "watchdog" if self._observer is not None else ("poll" if self._thread else "stopped")

    def scan_once(self) -> Tuple[str, ...]:
        """比对快照并导入新增文件；同一批路径只会交给 importer 一次。"""
        with self._lock:
            current = snapshot_files(self.folders, self.formats)
            new = new_files_since(self._snapshot, current)
            self.scans += 1
            if not new:
                self._snapshot = current
                return ()
            try:
                result = self.importer(list(new))
            except Exception as exc:
                logger.error(f"自动导入失败，保留快照以便下次重试: {exc}")
                return ()
            self._snapshot = current
            self.imported_batches += 1
            self.last_new_files = new
            self.last_result = result
            if self.on_import is not None:
                try:
                    self.on_import(new, result)
                except Exception as exc:
                    logger.debug(f"自动导入回调失败: {exc}")
            return new

    def _poll_loop(self) -> None:
        while not self._stop_event.wait(self.poll_interval):
            self.scan_once()

    def _start_watchdog(self) -> bool:
        """优先使用已安装的 watchdog；返回是否成功启动。"""
        if not self.use_watchdog or not self.folders:
            return False
        try:
            from watchdog.events import FileSystemEventHandler
            from watchdog.observers import Observer
        except ImportError:
            logger.info("watchdog 未安装，目录监听改用轮询线程")
            return False

        watcher = self

        class _Handler(FileSystemEventHandler):
            def on_any_event(self, event: Any) -> None:
                if getattr(event, "is_directory", False):
                    return
                watcher.scan_once()

        try:
            observer = Observer()
            for folder in self.folders:
                path = os.path.abspath(os.path.expanduser(folder))
                if os.path.isdir(path):
                    observer.schedule(_Handler(), path, recursive=True)
            observer.start()
            self._observer = observer
            return True
        except Exception as exc:
            logger.warning(f"watchdog 启动失败，改用轮询线程: {exc}")
            return False

    def start(self) -> "LibraryFolderWatcher":
        """启动监听；启动时已有文件不视为新增，避免重复导入整个书库。"""
        if self.running:
            return self
        self._snapshot = snapshot_files(self.folders, self.formats)
        self._stop_event.clear()
        if not self._start_watchdog():
            self._thread = threading.Thread(
                target=self._poll_loop, name="library-folder-watcher", daemon=True
            )
            self._thread.start()
        logger.info(
            f"书库目录监听已启动: folders={len(self.folders)} backend={self.backend}"
        )
        return self

    def stop(self) -> None:
        """停止 watchdog / 轮询线程，可被 shutdown 钩子安全重复调用。"""
        self._stop_event.set()
        if self._observer is not None:
            try:
                self._observer.stop()
                self._observer.join(timeout=2)
            except Exception as exc:
                logger.debug(f"停止 watchdog 失败: {exc}")
            self._observer = None
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
