"""
浏览器阅读器一键爬取调度器
==========================

与桌面端 ``OneClickCrawlManager`` 对齐：为所有开启「一键爬取」的网站并发执行
    抓取列表页 -> 提取书籍ID -> 增量去重 -> 启动 one_click 来源爬取任务

去重与代理判定直接复用 ``src/core/one_click_crawl_manager.py`` 的模块级共用函数，
不另起一套规则；不依赖 Textual App，可在统一 HTTP 服务进程中运行。
只向浏览器暴露公开状态字段，不下发真实路径、代理地址或站点内部配置。
"""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, List

from src.core.database_manager import DatabaseManager
from src.core.one_click_crawl_manager import (
    ONE_CLICK_CRAWL_FIELD,
    _is_enabled,
    build_site_proxy_config,
    filter_auto_crawl_novel_ids,
)
from src.utils.auto_crawl import AutoCrawlError, collect_book_urls
from src.utils.logger import get_logger
from src.utils.novel_id_extractor import extract_novel_ids

logger = get_logger(__name__)

_LOCK = threading.Lock()
_RUNNING = False
_RUN_SEQ = 0
_SITES: Dict[int, Dict[str, Any]] = {}
_STARTED_AT = 0.0
_FINISHED_AT = 0.0
_OWN_TASKS: set = set()
_PENDING_FINISHED: Dict[int, Dict[str, Any]] = {}
_CALLBACK_REGISTERED = False

_PUBLIC_SITE_FIELDS = (
    "site_id", "site_name", "status", "new_count",
    "success_count", "failed_count", "message", "updated_at",
)


def _register_callback() -> None:
    global _CALLBACK_REGISTERED
    if _CALLBACK_REGISTERED:
        return
    try:
        from src.core.crawler_manager import CrawlerManager
        CrawlerManager().register_one_click_status_callback(_on_task_status)
        _CALLBACK_REGISTERED = True
    except Exception as e:  # noqa: BLE001
        logger.error(f"注册浏览器一键爬取任务回调失败: {e}")


def _task_result(task: Any) -> Dict[str, Any]:
    from src.core.crawler_manager import CrawlStatus
    return {
        "success_count": int(getattr(task, "success_count", 0) or 0),
        "failed_count": int(getattr(task, "failed_count", 0) or 0),
        "status": "done" if task.status == CrawlStatus.COMPLETED else "task_failed",
        "updated_at": time.time(),
    }


def _on_task_status(task_id: str, task: Any) -> None:
    """仅更新本调度器发起的 one_click 任务终态统计。

    任务若在 ``start_crawl_task`` 返回并登记 task_id 之前就已完成，则按
    ``(site_id, one_click)`` 暂存结果，待站点登记时合并，避免统计丢失。
    """
    from src.core.crawler_manager import CRAWL_SOURCE_ONE_CLICK, CrawlStatus
    if task.status not in (CrawlStatus.COMPLETED, CrawlStatus.FAILED, CrawlStatus.STOPPED):
        return
    with _LOCK:
        if task_id in _OWN_TASKS:
            _OWN_TASKS.discard(task_id)
            for st in _SITES.values():
                if st.get("task_id") == task_id:
                    st.update(_task_result(task))
                    break
        elif _RUNNING and getattr(task, "source", "") == CRAWL_SOURCE_ONE_CLICK:
            sid = getattr(task, "site_id", None)
            if sid in _SITES:
                _PENDING_FINISHED[sid] = _task_result(task)
        seq = _RUN_SEQ
    _check_finished(seq)


def _check_finished(seq: int) -> None:
    global _RUNNING, _FINISHED_AT
    with _LOCK:
        if seq != _RUN_SEQ or not _RUNNING:
            return
        if _OWN_TASKS:
            return
        if not all(
            st.get("status") in ("no_new_books", "error", "done", "task_failed")
            for st in _SITES.values()
        ):
            return
        _RUNNING = False
        _FINISHED_AT = time.time()
    logger.info("浏览器一键爬取全部完成")


def _set_site(site_id: int, **updates: Any) -> None:
    with _LOCK:
        st = _SITES.get(site_id)
        if st is None:
            return
        st.update(updates)
        st["updated_at"] = time.time()
    _check_finished(_RUN_SEQ)


def _site_worker(seq: int, site: Dict[str, Any]) -> None:
    site_id = int(site.get("id") or 0)
    name = str(site.get("name") or site_id)
    try:
        auto_url = str(site.get("auto_crawl_url") or "").strip()
        if not auto_url:
            _set_site(site_id, status="error", message="未配置自动爬取地址")
            return

        _set_site(site_id, status="fetching")
        proxy_config, proxy_reason = build_site_proxy_config(DatabaseManager(), site)
        message = f"已跳过不可用代理：{proxy_reason}" if proxy_reason else ""

        urls = collect_book_urls(site, proxy_config)
        book_ids = extract_novel_ids(urls, site)
        fresh = filter_auto_crawl_novel_ids(DatabaseManager(), site_id, book_ids)
        with _LOCK:
            if seq != _RUN_SEQ:
                return
        if not fresh:
            _set_site(site_id, status="no_new_books", new_count=0, message=message or "无新增书籍")
            return

        from src.core.crawler_manager import CRAWL_SOURCE_ONE_CLICK, CrawlerManager
        task_id = CrawlerManager().start_crawl_task(
            site_id, fresh, proxy_config, source=CRAWL_SOURCE_ONE_CLICK
        )
        with _LOCK:
            if seq != _RUN_SEQ:
                return
            st = _SITES.get(site_id)
            if st is not None:
                st.update(status="started", new_count=len(fresh), success_count=0,
                          failed_count=0, task_id=task_id, message=message,
                          updated_at=time.time())
            pending = _PENDING_FINISHED.pop(site_id, None)
            if pending is not None:
                if st is not None:
                    st.update(pending)
            else:
                _OWN_TASKS.add(task_id)
        _check_finished(seq)
        logger.info(f"浏览器一键爬取 [{name}] 已启动任务: {len(fresh)} 本")
    except AutoCrawlError as e:
        logger.warning(f"浏览器一键爬取 [{name}] 自动获取失败: {e}")
        _set_site(site_id, status="error", message=str(e))
    except Exception as e:  # noqa: BLE001
        logger.exception(f"浏览器一键爬取 [{name}] 异常: {e}")
        _set_site(site_id, status="error", message=str(e))


def start_one_click_crawl() -> Dict[str, Any]:
    """启动一轮一键爬取，返回公开状态。"""
    global _RUNNING, _RUN_SEQ, _SITES, _STARTED_AT, _FINISHED_AT, _OWN_TASKS, _PENDING_FINISHED
    _register_callback()
    with _LOCK:
        if _RUNNING:
            return {"success": False, "error": "一键爬取正在进行中"}
        try:
            sites = [
                dict(s) for s in DatabaseManager().get_novel_sites()
                if s.get("id") and _is_enabled(s.get(ONE_CLICK_CRAWL_FIELD))
            ]
        except Exception as e:  # noqa: BLE001
            logger.error(f"读取一键爬取网站失败: {e}")
            return {"success": False, "error": f"读取网站配置失败：{e}"}
        if not sites:
            return {"success": False, "error": "没有开启「一键爬取」的网站"}

        _RUN_SEQ += 1
        seq = _RUN_SEQ
        _RUNNING = True
        _STARTED_AT = time.time()
        _FINISHED_AT = 0.0
        _OWN_TASKS = set()
        _PENDING_FINISHED = {}
        _SITES = {}
        for site in sites:
            sid = int(site["id"])
            _SITES[sid] = {
                "site_id": sid,
                "site_name": str(site.get("name") or sid),
                "status": "waiting",
                "new_count": 0,
                "success_count": 0,
                "failed_count": 0,
                "message": "",
                "updated_at": _STARTED_AT,
            }

    for site in sites:
        threading.Thread(
            target=_site_worker,
            args=(seq, site),
            daemon=True,
            name=f"portal-one-click-site-{site.get('id')}",
        ).start()
    logger.info(f"浏览器一键爬取启动: {len(sites)} 个网站")
    return one_click_crawl_status()


def one_click_crawl_status() -> Dict[str, Any]:
    """返回公开的一键爬取状态与逐站进度（不含任何内部配置）。"""
    with _LOCK:
        items = [
            {k: st.get(k) for k in _PUBLIC_SITE_FIELDS}
            for st in sorted(_SITES.values(), key=lambda x: x["site_id"])
        ]
        return {
            "success": True,
            "running": _RUNNING,
            "started_at": _STARTED_AT,
            "finished_at": _FINISHED_AT,
            "sites": items,
            "summary": {
                "site_count": len(items),
                "new_count": sum(int(x["new_count"] or 0) for x in items),
                "success_count": sum(int(x["success_count"] or 0) for x in items),
                "failed_count": sum(int(x["failed_count"] or 0) for x in items),
            },
        }
