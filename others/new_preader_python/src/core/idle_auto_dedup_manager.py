"""
静置自动批量去重管理器
======================

系统静置超过配置的分钟数后，在后台线程执行一次完整的批量去重检测，
并把结果暂存到 dedup_staging，供之后人工打开「继续上次去重」处理。

设计要点：
* 只统计 Python 端（Textual 终端界面）的人为操作，浏览器端不算；
* 使用独立的静置计时，与静置自动爬取完全解耦：自动爬取、网络回调、
  后台任务都不会重置这里的计时，因此自动爬取不会被当成「非静置」；
* 全程不弹窗、不推送通知，只在日志中记录进度与结果；
* 使用独立的检测器状态（取消标志 / 执行器 / 缓存），执行期间不会被用户的
  取消、手动去重等其它操作打断，也不会清掉或改动其它任务的状态；
  只有退出系统的信号可以中止它。
* 多个 App 实例通过独立的文件锁抢占，避免重复执行耗时的全量检测。
"""
from __future__ import annotations

import os
import threading
import time
import weakref
from typing import Optional

from src.config.default_config import DEFAULT_CONFIG
from src.utils.logger import get_logger
from src.utils.process_lock import NonBlockingFileLock

logger = get_logger(__name__)

_DEFAULTS = DEFAULT_CONFIG.get("idle", {})
# 同一进程内可能同时存在多个 App 实例（如多个 Web 会话），每个实例的静置计时独立。
_ACTIVE_MANAGERS: set["IdleAutoDedupManager"] = set()
_ACTIVE_MANAGERS_LOCK = threading.Lock()


class IdleAutoDedupManager:
    """绑定在 App 实例上的静置自动去重检测器。"""

    CHECK_INTERVAL = 3.0
    MAX_PAUSE_SECONDS = 3600.0  # 合并异常未恢复时的兜底自动恢复时间

    def __init__(self, app) -> None:
        self.app = app
        self._lock = threading.Lock()
        self._last_activity = time.monotonic()
        self._browser_busy_until = 0.0
        self._dedup_active = False
        self._dedup_lock: Optional[NonBlockingFileLock] = None
        self._detector = None
        self._timeout_timer = None
        self._paused = False
        self._pause_started = 0.0
        self._timer = None
        self._started = False
        self._config_cache = None
        self._config_cached_at = 0.0

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def start(self) -> None:
        """启动静置检测（应从 App 主线程调用）。"""
        with _ACTIVE_MANAGERS_LOCK:
            _ACTIVE_MANAGERS.add(self)

        if self._started:
            return

        self.notify_activity("start")
        try:
            self._timer = self.app.set_interval(self.CHECK_INTERVAL, self._tick)
            self._started = True
        except Exception as e:
            logger.error(f"启动静置自动去重检测失败: {e}")

    def stop(self) -> None:
        """停止静置检测（App 退出时调用）。"""
        self._started = False
        self._release_dedup_lock()
        timer, self._timer = self._timer, None
        if timer is not None:
            try:
                timer.stop()
            except Exception:
                pass
        with _ACTIVE_MANAGERS_LOCK:
            _ACTIVE_MANAGERS.discard(self)

    # ------------------------------------------------------------------
    # 外部活动通知
    # ------------------------------------------------------------------
    def notify_activity(self, source: str = "tui", hold_seconds=None) -> None:
        """记录一次操作，重新计算静置时间。"""
        with self._lock:
            self._last_activity = time.monotonic()
            if source == "browser_reader":
                # 浏览器解析书籍很重，给自动去重设一个更长的让出窗口；
                # 桌面端整段打开流程可显式指定更长的 hold_seconds。
                try:
                    seconds = float(hold_seconds) if hold_seconds is not None else 8.0
                except (TypeError, ValueError):
                    seconds = 8.0
                seconds = max(0.0, seconds)
                self._browser_busy_until = time.monotonic() + seconds

    # ------------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------------
    def _get_config(self):
        config_manager = getattr(self.app, "config_manager", None)
        if config_manager is None:
            from src.config.config_manager import ConfigManager
            config_manager = ConfigManager.get_instance()
        return config_manager.get_config() or {}

    def _read_config(self):
        now = time.monotonic()
        if self._config_cache is not None and now - self._config_cached_at < 10.0:
            return self._config_cache
        cfg = self._get_config()
        idle_cfg = cfg.get("idle", {}) or {}
        enabled = bool(idle_cfg.get(
            "auto_dedup_enabled",
            _DEFAULTS.get("auto_dedup_enabled", False),
        ))
        try:
            minutes = int(idle_cfg.get(
                "auto_dedup_interval_minutes",
                _DEFAULTS.get("auto_dedup_interval_minutes", 30),
            ))
        except (TypeError, ValueError):
            minutes = int(_DEFAULTS.get("auto_dedup_interval_minutes", 30))
        minutes = max(1, minutes)
        try:
            timeout = int(idle_cfg.get(
                "auto_dedup_timeout_minutes",
                _DEFAULTS.get("auto_dedup_timeout_minutes", 0),
            ))
        except (TypeError, ValueError):
            timeout = int(_DEFAULTS.get("auto_dedup_timeout_minutes", 0))
        timeout = max(0, timeout)
        try:
            cooldown_days = int(idle_cfg.get(
                "auto_dedup_cooldown_days",
                _DEFAULTS.get("auto_dedup_cooldown_days", 5),
            ))
        except (TypeError, ValueError):
            cooldown_days = int(_DEFAULTS.get("auto_dedup_cooldown_days", 5))
        cooldown_days = max(0, cooldown_days)
        self._config_cache = (enabled, minutes, timeout, cooldown_days)
        self._config_cached_at = now
        return self._config_cache

    # ------------------------------------------------------------------
    # 跨实例抢占锁（与静置爬取的锁相互独立）
    # ------------------------------------------------------------------
    def _get_dedup_lock(self) -> NonBlockingFileLock:
        cfg = self._get_config()
        config_dir = (cfg.get("paths", {}) or {}).get(
            "config_dir",
            DEFAULT_CONFIG.get("paths", {}).get("config_dir", "~/.config/new_preader"),
        )
        path = os.path.abspath(os.path.expanduser(
            os.path.join(str(config_dir), "idle_auto_dedup.lock")
        ))
        if self._dedup_lock is None or self._dedup_lock.path != path:
            self._release_dedup_lock()
            self._dedup_lock = NonBlockingFileLock(path)
        return self._dedup_lock

    def _get_last_run_marker_path(self) -> str:
        """上次自动去重完成时间的标记文件（跨实例、跨重启共享）。"""
        cfg = self._get_config()
        config_dir = (cfg.get("paths", {}) or {}).get(
            "config_dir",
            DEFAULT_CONFIG.get("paths", {}).get("config_dir", "~/.config/new_preader"),
        )
        return os.path.abspath(os.path.expanduser(
            os.path.join(str(config_dir), "idle_auto_dedup_last_run.txt")
        ))

    def _get_last_run_ts(self) -> Optional[float]:
        """读取上次自动去重完成的 Unix 时间戳；无记录/损坏返回 None。"""
        try:
            with open(self._get_last_run_marker_path(), "r", encoding="utf-8") as f:
                return float(f.read().strip())
        except (FileNotFoundError, ValueError, OSError):
            return None

    def _mark_last_run(self) -> None:
        """记录本次自动去重完成时间（原子写入）。"""
        try:
            path = self._get_last_run_marker_path()
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(str(time.time()))
            os.replace(tmp, path)
        except Exception as e:
            logger.debug(f"记录自动去重完成时间失败（可忽略）: {e}")

    def _release_dedup_lock(self) -> None:
        lock, self._dedup_lock = self._dedup_lock, None
        if lock is not None:
            lock.release()

    def _is_dedup_lock_held(self) -> bool:
        return self._dedup_lock is not None and self._dedup_lock.is_held

    def _acquire_dedup_lock(self) -> bool:
        lock = self._get_dedup_lock()
        try:
            return lock.acquire()
        except Exception as e:
            logger.error(f"抢占静置自动去重锁失败: {e}")
            self._release_dedup_lock()
            return False

    def _is_active(self) -> bool:
        with self._lock:
            return self._dedup_active

    def pause(self) -> bool:
        """暂停静默去重（手动合并优先），不丢弃已完成的检测进度。"""
        if not self._is_active():
            return False
        with self._lock:
            if self._paused:
                return True
            self._paused = True
            self._pause_started = time.monotonic()
        logger.info("静默去重已暂停（手动合并优先）")
        return True

    def resume(self) -> None:
        """恢复被暂停的静默去重，从原检查点继续。"""
        with self._lock:
            if not self._paused:
                return
            self._paused = False
            self._pause_started = 0.0
        logger.info("静默去重已恢复")

    def should_pause(self) -> bool:
        """供检测器检查点调用：返回 True 表示当前应阻塞等待。"""
        with self._lock:
            if not self._paused:
                return False
            if self._pause_started and time.monotonic() - self._pause_started > self.MAX_PAUSE_SECONDS:
                self._paused = False
                self._pause_started = 0.0
                logger.warning("静默去重暂停超过上限，已自动恢复")
                return False
            return True

    def request_stop(self) -> bool:
        """请求中止正在执行的静默去重（ESC 等显式停止入口）。"""
        if not self._is_active():
            return False
        with self._lock:
            detector = self._detector
            timeout_timer = self._timeout_timer
        try:
            if detector is not None:
                detector.request_cancel()
            if timeout_timer is not None:
                timeout_timer.cancel()
        except Exception as e:
            logger.debug(f"请求停止静默去重失败: {e}")
        logger.info("高优先级操作请求：已通知静默去重停止")
        return True

    def _finish(self, mark_last_run: bool = True) -> None:
        """一次去重结束：释放锁、按需记录完成时间并从完成时刻重新计时。"""
        logger.info("批量去重结束，释放跨实例锁")
        with self._lock:
            was_active = self._dedup_active
            self._dedup_active = False
            self._paused = False
            self._pause_started = 0.0
            self._last_activity = time.monotonic()
        self._release_dedup_lock()
        if was_active and mark_last_run:
            # 只有真正执行过（占用过资源）才写入标记，供跨实例冷却期共享；
            # 手动静默去重不应影响静置自动去重的冷却期。
            self._mark_last_run()

    def start_manual_silent_dedup(self, timeout_minutes: Optional[int] = None) -> bool:
        """手动触发一次静默去重：后台检测、暂存结果、完成后全局通知一次。

        Returns:
            True 表示已启动；False 表示已有去重任务在执行中。
        """
        if self._is_active():
            return False
        with self._lock:
            if self._dedup_active:
                return False
            self._dedup_active = True
            self._last_activity = time.monotonic()

        if timeout_minutes is None:
            timeout_minutes = self._read_config()[2]

        try:
            self.app.call_later(
                self._run_auto_dedup, timeout_minutes, True, "manual_silent"
            )
        except Exception as e:
            logger.error(f"启动手动静默去重失败: {e}")
            self._finish(mark_last_run=False)
            return False
        return True

    def _notify_manual(self, key: str, severity: str = "information", **kwargs) -> None:
        """手动静默去重的全局通知（线程安全）。"""
        if not getattr(self, "app", None):
            return

        def push() -> None:
            try:
                from src.locales.i18n_manager import get_global_i18n
                self.app.notify(get_global_i18n().t(key, **kwargs), severity=severity, timeout=8)
            except Exception as e:
                logger.debug(f"推送静默去重通知失败（可忽略）: {e}")

        try:
            self.app.call_from_thread(push)
        except Exception as e:
            logger.debug(f"推送静默去重通知失败（可忽略）: {e}")

    # ------------------------------------------------------------------
    # 定时检测
    # ------------------------------------------------------------------
    def _tick(self) -> None:
        """UI 线程只做纯内存判断，不做任何文件 IO / 书库读取，避免卡住界面。"""
        if not self._started:
            return
        try:
            enabled, minutes, timeout, cooldown_days = self._read_config()
            now = time.monotonic()

            # 开关关闭时持续推进静置起点，避免用户稍后开启时立刻触发历史静置。
            if not enabled:
                self._release_dedup_lock()
                with self._lock:
                    self._last_activity = now
                    self._dedup_active = False
                return

            # 本实例持有锁：检测线程仍在运行时不续期静置起点（后台任务不是人为活动）。
            if self._is_dedup_lock_held():
                if self._is_active():
                    return
                self._finish()
                return

            with self._lock:
                elapsed = now - self._last_activity

            if elapsed < minutes * 60:
                return

            # 冷却期：距上次自动去重完成不足 X 天时跳过，避免连续误用耗费资源。
            # 只在即将触发时才读标记文件，不会在每次 tick 都做文件 IO。
            if cooldown_days > 0:
                last_ts = self._get_last_run_ts()
                if last_ts is not None:
                    elapsed_days = (time.time() - last_ts) / 86400.0
                    if elapsed_days < cooldown_days:
                        logger.info(
                            f"静置自动去重处于冷却期：距上次完成仅 {elapsed_days:.2f} 天"
                            f"（设定 {cooldown_days} 天），跳过本次"
                        )
                        with self._lock:
                            self._last_activity = now
                        return

            # 非阻塞抢占锁；抢不到说明别的实例已在执行，本实例等待下一轮。
            if not self._acquire_dedup_lock():
                with self._lock:
                    self._last_activity = now
                return

            logger.info(f"系统静置已超过 {minutes} 分钟，自动执行批量去重（后台、无弹窗）")
            with self._lock:
                self._last_activity = now
                self._dedup_active = True
            # call_later 仅把「启动后台线程」这一轻量动作放到 UI 线程，
            # 书库读取、暂存读写、全量检测全部在后台线程完成。
            self.app.call_later(self._run_auto_dedup, timeout)
        except Exception as e:
            # 定时器回调异常必须吞掉，否则会导致界面事件循环异常。
            logger.error(f"静置自动去重检测异常: {e}", exc_info=True)
            self._finish()

    # ------------------------------------------------------------------
    # 执行：后台线程检测 + 静默暂存
    # ------------------------------------------------------------------
    def _run_auto_dedup(
        self,
        timeout_minutes: int = 15,
        notify_on_complete: bool = False,
        source: str = "idle_auto_dedup",
    ) -> None:
        """UI 线程只负责启动后台线程，绝不在这里读文件/读书库/做检测。

        notify_on_complete=True 用于手动静默去重：完成后推送一次全局通知。
        """
        manual = source == "manual_silent"

        def worker() -> None:
            try:
                from src.utils import dedup_staging
                from src.utils.book_duplicate_detector_v2 import SmartDuplicateDetectorV3

                # 书库快照、暂存读写全部在后台线程完成
                books = list(self.app.bookshelf.get_all_books())
                if len(books) < 2:
                    logger.info("书籍不足 2 本，跳过批量去重")
                    if manual:
                        self._notify_manual("duplicate_books.need_at_least_two", "warning")
                    return

                # 静置自动任务绝不覆盖已有人工处理进度；手动静默去重在入口处
                # 已经确认过覆盖，这里检查结果一致性即可。
                existing = dedup_staging.load_staging()
                if existing and not manual:
                    state = existing.get("state", {}) or {}
                    if (state.get("selected_books") or state.get("skipped_groups")
                            or state.get("viewed_groups")):
                        logger.info("已有人工处理进度的去重暂存，跳过本次静置自动去重")
                        return
                existing_saved_at = existing.get("saved_at") if existing else None

                # 独立的检测器状态：手动去重的取消、缓存清理、执行器关闭
                # 都不会打断本任务，本任务也不会改动其它操作使用的状态。
                # 完整执行 V3 的全部 4 级检测（哈希 / SimHash / 深度内容 / 文件名），
                # 与手动「批量去重」结果一致。
                owner = self

                class _IdleDedupDetector(SmartDuplicateDetectorV3):
                    # P4.15：与手动去重完全隔离的实例注册表（父级按 type(self) 取用）
                    _active_detectors = weakref.WeakSet()
                    _cancel_registry_lock = threading.Lock()
                    _active_executors = []
                    _executors_lock = threading.Lock()
                    _hash_cache = {}
                    _content_cache = {}
                    _fingerprint_cache = {}
                    _cache_lock = threading.Lock()
                    MAX_WORKERS = 2
                    # 开启深度检测阶段的细粒度进度上报
                    FINE_GRAINED_PROGRESS = True
                    # 用户操作时暂停多久再检查（秒）；离开操作后恢复全速
                    USER_ACTIVE_WINDOW = 2.0
                    USER_ACTIVE_SLEEP = 0.15

                    def is_cancelled(self) -> bool:
                        # 合并等重操作优先：在检查点原地挂起，恢复后从当前进度继续，
                        # 不丢弃已完成的检测结果。
                        try:
                            while owner.should_pause():
                                time.sleep(0.2)
                        except Exception:
                            pass
                        # 用户正在操作终端时让出 CPU/磁盘：检测器的指纹计算、
                        # 深度比对等重循环都会调用 is_cancelled()，在此短暂 sleep
                        # 即可整体降速。只在后台子类里做，不影响手动去重。
                        try:
                            now = time.monotonic()
                            with owner._lock:
                                last = owner._last_activity
                                browser_busy = now < owner._browser_busy_until
                            idle = now - last
                            if browser_busy:
                                # 浏览器正在解析书籍：更长时间让出 CPU/磁盘
                                time.sleep(0.5)
                            elif idle < type(self).USER_ACTIVE_WINDOW:
                                time.sleep(type(self).USER_ACTIVE_SLEEP)
                        except Exception:
                            pass
                        return super().is_cancelled()

                detector = _IdleDedupDetector()
                timed_out = threading.Event()
                with self._lock:
                    self._detector = detector

                timeout_timer = None
                if timeout_minutes and timeout_minutes > 0:
                    def on_timeout() -> None:
                        nonlocal timeout_timer
                        # 暂停期间不计时，合并结束后重新计算完整超时窗口
                        try:
                            if owner.should_pause():
                                timeout_timer = threading.Timer(int(timeout_minutes) * 60, on_timeout)
                                timeout_timer.daemon = True
                                timeout_timer.start()
                                with self._lock:
                                    self._timeout_timer = timeout_timer
                                return
                        except Exception:
                            pass
                        logger.warning(
                            f"静置自动去重超过 {timeout_minutes} 分钟，"
                            f"结束检测并暂存已完成部分"
                        )
                        timed_out.set()
                        detector.request_cancel()

                    timeout_timer = threading.Timer(int(timeout_minutes) * 60, on_timeout)
                    timeout_timer.daemon = True
                    timeout_timer.start()
                    with self._lock:
                        self._timeout_timer = timeout_timer
                else:
                    logger.info("静置自动去重未设置超时，将完整执行全部 4 级检测")

                # 进度日志：指纹阶段回调是 (completed//10, 书籍数)，
                # 阶段边界回调是 (百分比, 100)，统一折算到整体百分比。
                started = time.monotonic()
                progress_state = {"last_pct": -1, "last_log": 0.0}

                def progress_callback(current: int, total: int) -> None:
                    try:
                        if total == len(books):
                            # 指纹阶段占整体 0-10%：completed = current*10
                            completed = min(current * 10, len(books))
                            pct = int(completed / max(len(books), 1) * 10)
                            detail = f"指纹提取 {completed}/{len(books)} 本"
                        elif total == 100:
                            # 阶段边界：current 就是整体百分比
                            pct = int(current)
                            detail = ""
                        else:
                            # 深度检测阶段：按已处理的大小分组数映射到 60%-90%
                            pct = 60 + int(current / max(total, 1) * 30)
                            detail = f"深度比对 {current}/{total} 组"
                        pct = max(0, min(100, pct))

                        now = time.monotonic()
                        # 每提升 5% 或每 60 秒记录一次，避免刷屏
                        if pct - progress_state["last_pct"] < 5 and now - progress_state["last_log"] < 60:
                            return
                        progress_state["last_pct"] = pct
                        progress_state["last_log"] = now

                        elapsed = now - started
                        eta = ""
                        if pct > 0 and pct < 100:
                            remain = elapsed * (100 - pct) / pct
                            # 各阶段耗时差异大（深度比对占 30% 进度却最慢），
                            # 线性外推只作粗略参考
                            eta = f", 粗略预计剩余 {remain / 60:.1f} 分钟"
                        logger.info(
                            f"静置自动去重进度: {pct}%"
                            f"{'（' + detail + '）' if detail else ''}"
                            f", 已用 {elapsed / 60:.1f} 分钟{eta}"
                        )
                    except Exception:
                        pass

                try:
                    groups = detector._find_duplicates_impl(
                        books, progress_callback=progress_callback
                    ) or []
                finally:
                    if timeout_timer is not None:
                        timeout_timer.cancel()

                # 若合并尚未结束，暂存写入也要等它完成，避免与合并争用文件
                while owner.should_pause():
                    time.sleep(0.2)

                logger.info(
                    f"{'手动静默' if manual else '静置自动'}去重检测结束: {len(groups)} 组, "
                    f"耗时 {time.monotonic() - started:.1f} 秒, 超时={timed_out.is_set()}"
                )
                snapshot = dedup_staging.build_snapshot(
                    groups=groups,
                    selected_books=set(),
                    recommended_selected_books=set(),
                    skipped_groups=set(),
                    viewed_groups=set(),
                    current_group_index=0,
                    current_batch=0,
                    total_batches=1,
                    # 超时中断时标记未完成，人工恢复时会看到提示
                    processing_remaining=timed_out.is_set(),
                    elapsed_seconds=time.monotonic() - started,
                )
                # 标记结果来源，便于后续人工处理区分自动/手动静默任务。
                snapshot["source"] = source

                # 执行期间若暂存被用户改动（清除/另存），不覆盖用户的结果。
                current = dedup_staging.load_staging()
                current_saved_at = current.get("saved_at") if current else None
                if current_saved_at != existing_saved_at:
                    logger.info("暂存文件在执行期间被其他操作修改，跳过自动写入")
                    if manual:
                        self._notify_manual("duplicate_books.silent_staging_changed", "warning")
                    return

                # 静默模式没有重复结果时清掉旧暂存，避免残留的「继续上次去重」入口。
                if manual and not groups:
                    dedup_staging.clear_staging()
                    saved = True
                else:
                    saved = dedup_staging.save_staging(snapshot)

                if saved:
                    logger.info(f"批量去重结果已暂存: {len(groups)} 组")
                    if manual:
                        # 静默去重全程不弹窗，只在结束时全局通知一次
                        if groups:
                            self._notify_manual(
                                "duplicate_books.silent_complete", "success", count=len(groups)
                            )
                        else:
                            self._notify_manual("duplicate_books.silent_no_duplicates", "success")
                else:
                    logger.error("批量去重结果暂存失败")
                    if manual:
                        self._notify_manual("duplicate_books.silent_failed", "error")
            except Exception as e:
                logger.error(f"批量去重执行失败: {e}", exc_info=True)
                if manual:
                    self._notify_manual("duplicate_books.silent_failed", "error")
            finally:
                with self._lock:
                    self._detector = None
                    self._timeout_timer = None
                # 无论成功、跳过还是异常，都必须释放锁并重置计时，
                # 否则管理器会永久停在「执行中」，手动去重也一直被拦截。
                self._finish(mark_last_run=not manual)

        try:
            threading.Thread(
                target=worker, daemon=True, name="idle-auto-dedup"
            ).start()
        except Exception as e:
            logger.error(f"启动静置自动去重线程失败: {e}")
            self._finish()


def get_idle_auto_dedup_manager(app) -> IdleAutoDedupManager:
    """获取（并惰性创建）绑定在 App 上的静置自动去重管理器。"""
    manager = getattr(app, "_idle_auto_dedup_manager", None)
    if manager is None or manager.app is not app:
        manager = IdleAutoDedupManager(app)
        setattr(app, "_idle_auto_dedup_manager", manager)
    return manager


# ── 对话框模式去重检测的 App 级运行状态 ────────────────────────────────────
# 背景：对话框模式检测此前把「是否正在检测」记在 BatchOpsDialog 实例上；
# 用户离开批量页（实例销毁）再回来点「打开去重窗口」时拿到的是新实例，
# 标志回到 False，于是对正在后台跑的同一轮检测重复发起一次。
# 这里把状态提升到 App，作为单一真源；静默与弹窗两种入口都通过
# batch_ops_dialog._is_dedup_busy() 组合查询，互相视为「忙」但不切换形式。
_DIALOG_DEDUP_FLAG = "_dedup_dialog_detection_active"


def mark_dialog_dedup_running(app, active: bool) -> None:
    """登记 / 清除「对话框模式去重检测」的 App 级运行状态。"""
    if app is None:
        return
    try:
        setattr(app, _DIALOG_DEDUP_FLAG, bool(active))
    except Exception as e:
        logger.debug(f"登记对话框去重状态失败（可忽略）: {e}")


def is_dialog_dedup_running(app=None) -> bool:
    """是否有对话框模式的去重检测正在后台执行（跨页面实例）。"""
    if app is None:
        # 无 app 上下文时遍历存活管理器，尽力而为
        with _ACTIVE_MANAGERS_LOCK:
            managers = tuple(_ACTIVE_MANAGERS)
        return any(bool(getattr(getattr(m, "app", None), _DIALOG_DEDUP_FLAG, False))
                   for m in managers)
    return bool(getattr(app, _DIALOG_DEDUP_FLAG, False))


def notify_browser_reader_activity(active: bool = True, hold_seconds=None) -> None:
    """浏览器阅读器打开书籍开始/结束时通知后台去重让出 CPU/磁盘。

    浏览器请求不经过 Textual 的 on_event，不会触发终端的用户活动通知，
    因此这里显式通知所有存活的 App 实例。``hold_seconds`` 供桌面端整段
    打开流程指定更长的让出窗口，HTTP 路由沿用默认 8 秒。
    """
    with _ACTIVE_MANAGERS_LOCK:
        managers = tuple(_ACTIVE_MANAGERS)
    for manager in managers:
        try:
            if active:
                manager.notify_activity("browser_reader", hold_seconds=hold_seconds)
            else:
                with manager._lock:
                    manager._browser_busy_until = 0.0
        except Exception:
            pass


def is_idle_auto_dedup_running(app=None) -> bool:
    """查询是否有静置自动批量去重正在执行（含已触发、尚未启动线程的任务）。

    供手动批量去重入口判断是否应该跳过，避免重复发起耗时的全量检测。
    """
    if app is not None:
        manager = getattr(app, "_idle_auto_dedup_manager", None)
        return bool(manager is not None and manager._is_active())
    with _ACTIVE_MANAGERS_LOCK:
        managers = tuple(_ACTIVE_MANAGERS)
    return any(manager._is_active() for manager in managers)


def pause_idle_auto_dedup(app=None) -> bool:
    """暂停正在执行的静默去重，供手动合并等高优先级操作调用。"""
    if app is not None:
        manager = getattr(app, "_idle_auto_dedup_manager", None)
        return bool(manager is not None and manager.pause())
    with _ACTIVE_MANAGERS_LOCK:
        managers = tuple(_ACTIVE_MANAGERS)
    paused = False
    for manager in managers:
        try:
            paused = manager.pause() or paused
        except Exception:
            pass
    return paused


def resume_idle_auto_dedup(app=None) -> None:
    """恢复被暂停的静默去重，合并结束后必须调用。"""
    if app is not None:
        manager = getattr(app, "_idle_auto_dedup_manager", None)
        if manager is not None:
            manager.resume()
        return
    with _ACTIVE_MANAGERS_LOCK:
        managers = tuple(_ACTIVE_MANAGERS)
    for manager in managers:
        try:
            manager.resume()
        except Exception:
            pass


def request_stop_idle_auto_dedup(app=None) -> bool:
    """请求停止正在执行的静默去重，供 ESC 等显式停止入口调用。"""
    if app is not None:
        manager = getattr(app, "_idle_auto_dedup_manager", None)
        return bool(manager is not None and manager.request_stop())
    with _ACTIVE_MANAGERS_LOCK:
        managers = tuple(_ACTIVE_MANAGERS)
    stopped = False
    for manager in managers:
        try:
            stopped = manager.request_stop() or stopped
        except Exception:
            pass
    return stopped


def stop_idle_auto_dedup_manager(app=None) -> None:
    """停止静置自动去重检测器；显式传入 app 时只停止该 App 上的实例。"""
    if app is not None:
        manager = getattr(app, "_idle_auto_dedup_manager", None)
        if manager is not None:
            manager.stop()
        return
    with _ACTIVE_MANAGERS_LOCK:
        managers = tuple(_ACTIVE_MANAGERS)
    for manager in managers:
        manager.stop()
