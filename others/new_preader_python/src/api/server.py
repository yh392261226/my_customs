"""
API 服务器：基于标准库 http.server 的线程化 JSON 接口服务。

路由：
  GET  /api/health
  GET  /api/{books|websites|crawls}?page=&page_size=&q=
  GET  /api/{books|websites|crawls}/{pk}
  POST /api/{books|websites|crawls}
  PUT  /api/{books|websites|crawls}/{pk}
  DELETE /api/{books|websites|crawls}/{pk}
  POST /api/{books|websites|crawls}/batch
  POST /api/fill-missing
  POST /api/merge
  POST /api/batch
  POST /api/crawls/run
  GET  /api/crawls/tasks/{id}
  POST /api/crawls/tasks/{id}/cancel

说明：/api/* 路由分发已抽为模块级 dispatch_api()，可被浏览器阅读器的
统一服务（browser_reader_server_manager）直接复用，无需单独监听端口；
独立启动方式（start_api_server）仍保留以兼容旧调用。
"""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict
from urllib.parse import unquote

from . import routes
from .http_utils import send_json, send_error, read_json_body, parse_query, get_str
from src.utils.request_origin_guard import apply_cors_headers, guard_request_source

COLLECTIONS = ("books", "websites", "crawls")

# 服务端密钥：由 set_api_secret/start_api_server 注入；为空表示开放模式（不校验）
_API_SECRET = ""
# 动态密钥提供者：由浏览器阅读器统一服务注册，使密钥改动无需重启服务即可生效
_API_SECRET_PROVIDER = None
# 打开书籍回调：由上层（管理器）注入，签名为 open_cb(path) -> (success, message) 或 bool
_OPEN_BOOK_CB = None


def set_open_book_callback(cb) -> None:
    """注册“打开书籍”回调，使浏览器端可请求服务端打开某本书用于阅读。"""
    global _OPEN_BOOK_CB
    _OPEN_BOOK_CB = cb


def set_api_secret(secret) -> None:
    """注入服务端密钥（与进度服务共用 browser_server.api_secret）。"""
    global _API_SECRET
    _API_SECRET = secret or ""


def set_api_secret_provider(provider) -> None:
    """注册动态密钥提供者：``provider()`` 返回当前密钥，空字符串表示开放模式；
    传 ``None`` 可注销，退回静态的 ``_API_SECRET``。

    浏览器阅读器统一服务用它让设置中心「清空密钥」/「修改密钥」立即生效，
    不必重启服务，也不必担心调用方忘了同步静态的 ``_API_SECRET``。
    """
    global _API_SECRET_PROVIDER
    _API_SECRET_PROVIDER = provider


def get_api_secret() -> str:
    """返回当前生效的密钥；空字符串表示不校验密钥（开放模式）。"""
    provider = _API_SECRET_PROVIDER
    if provider is not None:
        try:
            return str(provider() or "").strip()
        except Exception:
            pass
    return str(_API_SECRET or "").strip()


def raw_request_path(handler: BaseHTTPRequestHandler) -> str:
    """从原始请求行解析路径，避免 %2F 等被 HTTP 服务器提前解码为 / 而破坏路由。"""
    line = getattr(handler, "raw_requestline", None)
    if isinstance(line, bytes):
        line = line.decode("iso-8859-1")
    parts = line.split()
    if len(parts) >= 2:
        return parts[1]
    return handler.path


def check_auth(handler: BaseHTTPRequestHandler) -> bool:
    """校验请求密钥。服务端未配置密钥时放行（开放模式）。"""
    secret = get_api_secret()
    if not secret:
        # 开放模式：忽略浏览器书签里残留的 ?key= 和 localStorage 里的旧密钥
        return True
    provided = (handler.headers.get("X-API-Key") or "").strip()
    if not provided:
        auth = handler.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            provided = auth[len("Bearer "):].strip()
    if not provided:
        q = parse_query(raw_request_path(handler))
        vals = q.get("key")
        provided = str((vals[0] if vals else "") or "").strip()
    return provided == secret


def is_api_path(path: str) -> bool:
    """判断请求路径是否属于 /api/* 数据接口。"""
    return path == "/api" or path.startswith("/api/")


def _send_route_result(handler: BaseHTTPRequestHandler, fn, *args,
                       missing_status: int = 404) -> None:
    """P3.20：把路由函数结果统一映射为 HTTP 响应（复用错误/成功码决策）。"""
    try:
        result = fn(*args)
    except Exception as e:  # noqa: BLE001 - 接口层不向客户端泄漏栈
        send_error(handler, 500, f"爬取任务接口异常: {e}")
        return
    send_json(handler, 200 if result.get("success") else missing_status, result)


def dispatch_crawl_api(handler: BaseHTTPRequestHandler, method: str,
                       raw_path: str, body: Dict[str, Any]) -> bool:
    """P3.20：处理爬取任务 API；返回 True 表示已响应。

    ``crawls`` 同时是通用 CRUD 集合名，因此本函数必须在
    ``/api/{collection}/{pk}`` 之前调用，否则 "run" / "tasks" 会被当成
    crawl_history 的主键。鉴权仍由 ``dispatch_api`` 开头的 ``check_auth`` 统一负责。
    """
    parts = [part for part in raw_path.split("/") if part]
    if len(parts) < 3 or parts[:2] != ["api", "crawls"]:
        return False

    if len(parts) == 3 and parts[2] == "run":
        if method != "POST":
            send_error(handler, 405, "Method Not Allowed")
            return True
        _send_route_result(handler, routes.route_crawl_run, body, missing_status=400)
        return True

    if parts[2] == "tasks" and len(parts) in (4, 5):
        task_id = unquote(parts[3])
        if len(parts) == 4 and method == "GET":
            _send_route_result(handler, routes.route_crawl_task_status, task_id)
            return True
        if len(parts) == 5 and parts[4] == "cancel" and method == "POST":
            _send_route_result(handler, routes.route_crawl_task_cancel, task_id)
            return True
        send_error(handler, 405, "Method Not Allowed")
        return True
    return False


def dispatch_api(handler: BaseHTTPRequestHandler) -> None:
    """在任意 BaseHTTPRequestHandler 上分发 /api/* 请求（含密钥校验）。"""
    if not guard_request_source(handler):
        return
    if not check_auth(handler):
        send_error(handler, 401, "拒绝访问：密钥无效或未提供")
        return
    method = handler.command
    rp = raw_request_path(handler)
    raw_path = rp.split("?")[0]
    query = parse_query(rp)

    # 上传是原始文件体，不能走 JSON body 解析，必须在通用路由前处理。
    if raw_path == "/api/upload_book":
        if method == "POST":
            send_json(handler, 200, routes.route_upload_book(handler))
        else:
            send_error(handler, 405, "Method Not Allowed")
        return

    body = {}
    if method in ("POST", "PUT"):
        ok, data = read_json_body(handler)
        if not ok:
            send_error(handler, 400, data.get("error", "无效的请求体"))
            return
        body = data

    if raw_path == "/api/health":
        if method == "GET":
            send_json(handler, 200, routes.route_health())
        else:
            send_error(handler, 405, "Method Not Allowed")
        return

    # 浏览器书库专用接口：不下发 path/metadata，避免书库页面拿到真实目录。
    # 必须放在通用 /api/{collection}/{pk} 路由之前，否则 "index" 会被当成书籍主键。
    if raw_path == "/api/portal/books/index":
        if method == "GET":
            send_json(handler, 200, routes.route_portal_book_index())
        else:
            send_error(handler, 405, "Method Not Allowed")
        return
    if raw_path == "/api/portal/books":
        if method == "GET":
            send_json(handler, 200, routes.route_portal_book_list(query))
        else:
            send_error(handler, 405, "Method Not Allowed")
        return

    # N11.1：单书管理（详情 / 改 / 删 / 预览 / 章节搜索 / 编辑器），全以公开 book_key 寻址
    if raw_path.startswith("/api/portal/books/"):
        tail = [unquote(p) for p in raw_path[len("/api/portal/books/"):].split("/") if p]
        if len(tail) == 1 and tail[0]:
            key = tail[0]
            if method == "GET":
                send_json(handler, 200, routes.route_portal_book_detail(key))
            elif method == "PUT":
                send_json(handler, 200, routes.route_portal_book_update(key, body))
            elif method == "DELETE":
                flag = (query.get("delete_file") or ["0"])[0] in ("1", "true", "yes")
                send_json(handler, 200, routes.route_portal_book_delete(key, flag))
            else:
                send_error(handler, 405, "Method Not Allowed")
            return
        if len(tail) == 2 and tail[0]:
            key, action = tail
            if action == "preview" and method == "GET":
                send_json(handler, 200, routes.route_portal_book_preview(key, query))
            elif action == "chapters" and method == "GET":
                send_json(handler, 200, routes.route_portal_book_chapters(key, query))
            elif action == "editor" and method == "POST":
                host = (handler.headers.get("Host") or "").split(":")[0]
                send_json(handler, 200, routes.route_portal_book_editor(key, host))
            elif action == "system-editor" and method == "POST":
                send_json(handler, 200, routes.route_portal_book_system_editor(key))
            else:
                send_error(handler, 405, "Method Not Allowed")
            return
        send_error(handler, 404, "Not Found")
        return

    # N11.2–N11.4：书库爬取管理 / 合并 / 补足章节（均在通用集合路由之前）
    if raw_path == "/api/portal/crawl/sites":
        if method == "GET":
            send_json(handler, 200, routes.route_portal_crawl_sites())
        else:
            send_error(handler, 405, "Method Not Allowed")
        return
    if raw_path == "/api/portal/crawl/history":
        if method == "GET":
            send_json(handler, 200, routes.route_portal_crawl_history(query))
        else:
            send_error(handler, 405, "Method Not Allowed")
        return
    if raw_path.startswith("/api/portal/crawl/monitor/"):
        action = raw_path[len("/api/portal/crawl/monitor/"):].strip("/")
        if action in ("start", "stop") and method == "POST":
            send_json(handler, 200, routes.route_portal_tab_monitor(action, body))
        elif action == "poll" and method == "GET":
            send_json(handler, 200, routes.route_portal_tab_monitor("poll", {}))
        else:
            send_error(handler, 405, "Method Not Allowed")
        return
    if raw_path.startswith("/api/portal/one-click-crawl/"):
        action = raw_path[len("/api/portal/one-click-crawl/"):].strip("/")
        if action == "start" and method == "POST":
            send_json(handler, 200, routes.route_portal_one_click_crawl("start"))
        elif action == "status" and method == "GET":
            send_json(handler, 200, routes.route_portal_one_click_crawl("status"))
        else:
            send_error(handler, 405, "Method Not Allowed")
        return
    if raw_path == "/api/portal/crawl/succeeded-ids":
        if method == "POST":
            send_json(handler, 200, routes.route_portal_crawl_succeeded_ids(body))
        else:
            send_error(handler, 405, "Method Not Allowed")
        return
    if raw_path == "/api/portal/merge":
        if method == "POST":
            send_json(handler, 200, routes.route_portal_merge(body))
        else:
            send_error(handler, 405, "Method Not Allowed")
        return
    if raw_path == "/api/portal/fill-missing/analyze":
        if method == "POST":
            send_json(handler, 200, routes.route_portal_fill_analyze(body))
        else:
            send_error(handler, 405, "Method Not Allowed")
        return
    if raw_path == "/api/portal/fill-missing/execute":
        if method == "POST":
            send_json(handler, 200, routes.route_portal_fill_execute(body))
        else:
            send_error(handler, 405, "Method Not Allowed")
        return

    # P6.17：书库页笔记/标注导出（JSON / Markdown）与导入，走 dispatch_api 既有密钥与来源防护
    if raw_path == "/api/portal/annotations/export":
        if method != "GET":
            send_error(handler, 405, "Method Not Allowed")
            return
        result = routes.route_portal_annotations_export()
        fmt = (query.get("format") or ["json"])[0]
        if fmt in ("markdown", "md"):
            from src.utils.browser_reader_server_manager import render_portal_annotations_markdown
            payload = render_portal_annotations_markdown(result).encode("utf-8")
            handler.send_response(200)
            handler.send_header("Content-Type", "text/markdown; charset=utf-8")
            handler.send_header("Content-Disposition", 'attachment; filename="newreader_notes.md"')
            handler.send_header("Content-Length", str(len(payload)))
            apply_cors_headers(handler)
            handler.end_headers()
            handler.wfile.write(payload)
        else:
            send_json(handler, 200, result)
        return
    if raw_path == "/api/portal/annotations/import":
        if method == "POST":
            send_json(handler, 200, routes.route_portal_annotations_import(body))
        else:
            send_error(handler, 405, "Method Not Allowed")
        return

    if raw_path == "/api/books/index":
        if method == "GET":
            send_json(handler, 200, routes.route_book_index())
        else:
            send_error(handler, 405, "Method Not Allowed")
        return

    parts = [p for p in raw_path.split("/") if p]
    if len(parts) >= 2 and parts[0] == "api":
        seg = parts[1]

        # P3.20：爬取任务 API 优先于通用集合路由
        if dispatch_crawl_api(handler, method, raw_path, body):
            return

        if seg in COLLECTIONS:
            collection = seg
            if len(parts) == 2:
                if method == "GET":
                    send_json(handler, 200, routes.route_list(collection, query))
                elif method == "POST":
                    res = routes.route_create(collection, body, handler)
                    if res is not None:
                        send_json(handler, 200, res)
                else:
                    send_error(handler, 405, "Method Not Allowed")
                return

            if len(parts) == 3 and parts[2] == "batch":
                if method == "POST":
                    res = routes.route_batch_collection(collection, body, handler)
                    if res is not None:
                        send_json(handler, 200, res)
                else:
                    send_error(handler, 405, "Method Not Allowed")
                return

            if len(parts) == 3:
                pk = routes._coerce_pk(collection, unquote(parts[2]))
                if method == "GET":
                    item = routes.route_get(collection, pk)
                    if item is None:
                        send_error(handler, 404, "记录不存在")
                    else:
                        send_json(handler, 200, item)
                elif method == "PUT":
                    res = routes.route_update(collection, pk, body, handler)
                    if res is not None:
                        send_json(handler, 200, res)
                elif method == "DELETE":
                    res = routes.route_delete(collection, pk, handler)
                    if res is not None:
                        send_json(handler, 200, res)
                else:
                    send_error(handler, 405, "Method Not Allowed")
                return

        if seg == "fill-missing" and len(parts) == 2:
            if method == "POST":
                res = routes.route_fill_missing(body, handler)
                if res is not None:
                    send_json(handler, 200, res)
            else:
                send_error(handler, 405, "Method Not Allowed")
            return

        if seg == "merge" and len(parts) == 2:
            if method == "POST":
                res = routes.route_merge(body, handler)
                if res is not None:
                    send_json(handler, 200, res)
            else:
                send_error(handler, 405, "Method Not Allowed")
            return

        if seg == "batch" and len(parts) == 2:
            if method == "POST":
                coll = (body.get("collection") or "")
                if coll not in COLLECTIONS:
                    send_error(handler, 400, "无效的 collection")
                    return
                res = routes.route_batch_collection(coll, body, handler)
                if res is not None:
                    send_json(handler, 200, res)
            else:
                send_error(handler, 405, "Method Not Allowed")
            return

        if seg == "open_book" and len(parts) == 2:
            if method == "POST":
                res = routes.route_open_book(body, _OPEN_BOOK_CB)
                send_json(handler, 200, res)
            else:
                send_error(handler, 405, "Method Not Allowed")
            return

        if seg == "distinct" and len(parts) == 2:
            if method == "GET":
                res = routes.route_distinct(get_str(query, "collection"), query)
                if res is not None:
                    send_json(handler, 200, res)
            else:
                send_error(handler, 405, "Method Not Allowed")
            return

    send_error(handler, 404, "Not Found")


class ApiHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # 禁用访问日志
        pass

    def _raw_path(self) -> str:
        return raw_request_path(self)

    def _check_auth(self) -> bool:
        return check_auth(self)

    def _dispatch(self):
        dispatch_api(self)

    def do_GET(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch()

    def do_PUT(self):
        self._dispatch()

    def do_DELETE(self):
        self._dispatch()

    def do_OPTIONS(self):
        if not guard_request_source(self):
            return
        self.send_response(200)
        apply_cors_headers(self)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Book-ID, X-API-Key")
        self.end_headers()


def start_api_server(host: str = "localhost", port: int = 54322, secret: str = None):
    """独立启动 API 服务器（兼容旧调用），返回 (server, thread)。secret 非空时要求客户端密钥一致。"""
    # 独立服务以显式传入的 secret 为准，不受统一服务注册的动态提供者影响
    set_api_secret_provider(None)
    set_api_secret(secret)
    server = ThreadingHTTPServer((host, port), ApiHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def get_api_base_url() -> str:
    """根据配置计算浏览器阅读器应连接的后端接口地址。"""
    try:
        from src.config.config_manager import ConfigManager
        cfg = ConfigManager.get_instance().get_config()
        bc = cfg.get("browser_server", {})
        base = (bc.get("api_base_url") or "").strip()
        if base:
            return base.rstrip("/")
        host = bc.get("host", "localhost")
        # 统一服务：/api/* 已并入浏览器阅读器服务（browser_server.port）
        port = int(bc.get("port", 54321))
        return f"http://{host}:{port}"
    except Exception:  # noqa: BLE001
        return "http://localhost:54321"
