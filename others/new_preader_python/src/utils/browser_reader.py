"""
自定义浏览器阅读器模块

提供在浏览器中打开书籍的功能，支持自定义样式（背景、字体、颜色等）
支持阅读进度同步到数据库
"""

import os
import asyncio
import platform
import tempfile
import webbrowser
import json
import re
import time
import uuid
from typing import Dict, Any, Optional, Callable
from pathlib import Path
from http.server import HTTPServer, BaseHTTPRequestHandler
from threading import Thread
from urllib.parse import parse_qs, urlparse
from html import escape as _html_escape
from src.utils.request_origin_guard import apply_cors_headers


def progress_timestamp_ms(data: Any) -> float:
    """P6.6：从阅读进度记录提取毫秒时间戳，供本地/服务端进度冲突比较。

    兼容 ``updated_at`` / ``timestamp`` / ``last_read_date`` 三类字段；数值按
    秒或毫秒自动识别，字符串支持 ISO 8601 与纯数字。缺失时返回 0，让调用方
    以「弹窗询问」代替静默覆盖。
    """
    if not isinstance(data, dict):
        return 0.0
    for key in ("updated_at", "timestamp", "last_read_date"):
        value = data.get(key)
        if value is None or value == "":
            continue
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            number = float(value)
            return number * 1000.0 if number < 1e11 else number
        if isinstance(value, str):
            try:
                from datetime import datetime
                return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp() * 1000.0
            except (ValueError, TypeError):
                try:
                    number = float(value.strip())
                    return number * 1000.0 if number < 1e11 else number
                except ValueError:
                    continue
    return 0.0

from src.utils.logger import get_logger
from src.utils.book_identity import (
    book_key_for_path, is_book_key, known_book_paths, resolve_path_by_book_key,
)

logger = get_logger(__name__)

# 浏览器阅读器支持的二进制电子书格式（交由后端解析器统一处理）
_BROWSER_READER_BINARY_FORMATS = {".epub", ".mobi", ".azw", ".azw3", ".pdf"}

# P6.15：HTTP /reader 大书正文分片阈值与目标片段大小（以字符数近似字节）。
READER_CHUNK_THRESHOLD = 5 * 1024 * 1024
READER_CHUNK_TARGET = 256 * 1024


class ReaderContentChunks:
    """大书正文分片单一真源：切分、首屏内容、按需片段与懒加载脚本。

    只在「闭合后标签栈为空」的顶层块级标签边界切分，保证每个片段都能独立
    插入 ``#content``；不能安全切分时 ``splittable`` 为 False，调用方回退整本内嵌。
    """

    _TAG_RE = re.compile(r"<(/?)([A-Za-z][\w:.-]*)([^>]*)>", re.S)
    _VOID_TAGS = frozenset({
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    })
    _LOADER_TEMPLATE = r"""
<div id="brChunkAnchor" data-br-chunks="__BR_CHUNK_TOTAL__" style="text-align:center;padding:18px;color:#888;font-size:14px"></div>
<script>
(function(){
  var total = __BR_CHUNK_TOTAL__;
  var endpoint = __BR_CHUNK_ENDPOINT__;
  var anchor = document.getElementById('brChunkAnchor');
  if (!anchor) return;
  var loaded = 1, busy = false, failed = false;
  function status(text){ anchor.textContent = text || ''; }
  function refresh(){
    try { if (typeof window.brOnChunkLoaded === 'function') window.brOnChunkLoaded(loaded, total); } catch(e) {}
    try { document.dispatchEvent(new CustomEvent('br:chunkloaded', {detail:{loaded:loaded,total:total}})); } catch(e) {}
  }
  function maybeLoad(){
    if (busy || failed || loaded >= total) return;
    if (anchor.getBoundingClientRect().top < window.innerHeight + 1500) loadNext();
  }
  function loadNext(){
    if (busy || failed || loaded >= total) return Promise.resolve(false);
    busy = true;
    return fetch(endpoint + loaded, {credentials:'same-origin'})
      .then(function(res){
        if (!res.ok) throw new Error('HTTP ' + res.status);
        return res.json();
      })
      .then(function(data){
        if (!data || data.success !== true || typeof data.html !== 'string') throw new Error('bad chunk');
        anchor.insertAdjacentHTML('beforebegin', data.html);
        loaded += 1;
        status(loaded >= total ? '' : '正在加载后续正文 (' + loaded + '/' + total + ')');
        refresh();
        setTimeout(maybeLoad, 30);
        return true;
      })
      .catch(function(){
        failed = true;
        status('后续正文加载失败，点击此处重试 (' + loaded + '/' + total + ')');
        return false;
      })
      .then(function(ok){ busy = false; return ok; });
  }
  anchor.addEventListener('click', function(){ failed = false; loadNext(); });
  window.brReaderChunks = {
    get loaded(){ return loaded; },
    get total(){ return total; },
    loadNext: loadNext,
    retry: function(){ failed = false; return loadNext(); },
    loadAll: function(){
      return loadNext().then(function step(ok){
        if (!ok || loaded >= total) return loaded;
        return loadNext().then(step);
      });
    }
  };
  /* 目录重建去重：末片立即重建，中间片合并到 80ms 尾随帧；generateTOC 自身清空 tocList，幂等。 */
  var tocRebuildTimer = null;
  window.brOnChunkLoaded = function(loaded, total){
    var isLast = typeof loaded === 'number' && typeof total === 'number' && loaded >= total;
    if (isLast) {
      if (tocRebuildTimer !== null) { clearTimeout(tocRebuildTimer); tocRebuildTimer = null; }
      try { if (typeof generateTOC === 'function') generateTOC(); } catch(e) {}
      return;
    }
    if (tocRebuildTimer !== null) return;
    tocRebuildTimer = setTimeout(function(){
      tocRebuildTimer = null;
      try { if (typeof generateTOC === 'function') generateTOC(); } catch(e) {}
    }, 80);
  };
  if ('IntersectionObserver' in window) {
    try {
      new IntersectionObserver(function(entries){
        for (var i = 0; i < entries.length; i++) if (entries[i].isIntersecting) maybeLoad();
      }, {rootMargin: '1500px 0px'}).observe(anchor);
    } catch(e) {}
  }
  window.addEventListener('scroll', maybeLoad, {passive: true});
  window.addEventListener('resize', maybeLoad);
  /* 首屏可交互后按空闲帧补齐余下片段，让目录 / 搜索 / 进度恢复仍覆盖全书。 */
  var idle = window.requestIdleCallback || function(cb){ return setTimeout(cb, 200); };
  function pump(){
    if (loaded >= total || failed) return;
    idle(function(){ loadNext().then(function(){ setTimeout(pump, 0); }); }, {timeout: 2000});
  }
  setTimeout(pump, 1200);
  setTimeout(maybeLoad, 100);
})();
</script>
"""

    def __init__(self, content: str, threshold: int = READER_CHUNK_THRESHOLD,
                 target: int = READER_CHUNK_TARGET):
        self.threshold = max(0, int(threshold))
        self.target = max(1, int(target))
        self.chunks = self._split(content or "")
        # 已成功分片时不保留整本字符串，避免缓存里再存一份 20MB 副本
        self.full = "" if self.chunks else (content or "")

    @property
    def count(self) -> int:
        return len(self.chunks)

    @property
    def splittable(self) -> bool:
        return len(self.chunks) > 1

    def initial(self) -> str:
        return self.chunks[0] if self.chunks else self.full

    def chunk(self, index: Any) -> str:
        """按序号取片段；越界/非法序号返回空串，调用方据此回 404。"""
        try:
            i = int(index)
        except (TypeError, ValueError):
            return ""
        return self.chunks[i] if 0 <= i < len(self.chunks) else ""

    def content_html(self, endpoint: str) -> str:
        """供 create_reader_html 的 content 参数：首屏片段 + 懒加载脚本。"""
        if not self.splittable:
            return self.full
        return self.initial() + self.loader_html(endpoint)

    def loader_html(self, endpoint: str) -> str:
        return (self._LOADER_TEMPLATE
                .replace("__BR_CHUNK_TOTAL__", str(self.count))
                .replace("__BR_CHUNK_ENDPOINT__", json.dumps(str(endpoint), ensure_ascii=False)))

    def _split(self, content: str) -> list:
        if len(content) < self.threshold:
            return []
        boundaries = self._top_level_boundaries(content)
        if not boundaries:
            return []
        pieces, start, bi = [], 0, 0
        while start < len(content):
            goal = min(start + self.target, len(content))
            cut = len(content)
            while bi < len(boundaries):
                pos = boundaries[bi]
                if pos < goal:
                    bi += 1
                    continue
                cut = pos
                bi += 1
                break
            if cut <= start:
                cut = goal
            if cut >= len(content):
                pieces.append(content[start:])
                break
            pieces.append(content[start:cut])
            start = cut
        if len(pieces) < 2 or sum(len(p) for p in pieces) != len(content):
            return []
        return pieces

    def _top_level_boundaries(self, content: str) -> list:
        """记录闭合后标签栈为空的位置，避免把嵌套标签拆到两个片段里。"""
        stack, boundaries = [], []
        for match in self._TAG_RE.finditer(content):
            closing, tag, attrs = match.group(1), match.group(2).lower(), match.group(3)
            if not closing:
                if tag in self._VOID_TAGS or attrs.rstrip().endswith("/"):
                    continue
                stack.append(tag)
                continue
            if tag in self._VOID_TAGS:
                continue
            if tag in stack:
                while stack and stack.pop() != tag:
                    pass
            if not stack:
                boundaries.append(match.end())
        return boundaries

# 浏览器内加密 PDF 解锁逻辑：检测到占位符后向后端请求，需要密码则弹框二次请求
ENCRYPTED_PDF_JS = r"""
(function(){
  'use strict';
  function brBookKey(){
    var ph = document.getElementById('br-encrypted-book');
    if (ph && ph.getAttribute('data-book-key')) return ph.getAttribute('data-book-key');
    if (window.__BR_BOOK_KEY__) return window.__BR_BOOK_KEY__;
    return '';
  }
  function brShowPwd(message, onSubmit){
    var overlay = document.getElementById('brPdfPwdOverlay');
    if (!overlay){
      overlay = document.createElement('div');
      overlay.id = 'brPdfPwdOverlay';
      overlay.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:10005;display:flex;align-items:center;justify-content:center;';
      overlay.innerHTML = '<div class="br-modal" style="background:#fff;color:#222;border-radius:10px;padding:20px;min-width:300px;max-width:90vw;">'
        + '<h3 style="margin-top:0">🔒 本书已加密</h3>'
        + '<div class="br-pwd-row" style="display:flex;gap:6px;margin:8px 0;">'
        + '<input type="password" id="brPdfPwdInput" placeholder="请输入PDF密码" autocomplete="off" style="flex:1;padding:8px;border:1px solid #ccc;border-radius:5px;">'
        + '</div>'
        + '<div class="br-modal-msg" id="brPdfPwdMsg" style="color:#e53935;font-size:12px;min-height:16px;margin:4px 0;"></div>'
        + '<div class="br-modal-btns" style="display:flex;gap:8px;justify-content:flex-end;">'
        + '<button class="br-cancel" id="brPdfPwdCancel" style="padding:6px 12px;border:none;border-radius:5px;background:#bbb;color:#222;cursor:pointer;">取消</button>'
        + '<button class="br-ok" id="brPdfPwdOk" style="padding:6px 12px;border:none;border-radius:5px;background:#2e7d32;color:#fff;cursor:pointer;">解锁</button>'
        + '</div></div>';
      document.body.appendChild(overlay);
    }
    var msgEl = overlay.querySelector('#brPdfPwdMsg');
    if (msgEl) msgEl.textContent = message || '';
    var input = overlay.querySelector('#brPdfPwdInput');
    var okBtn = overlay.querySelector('#brPdfPwdOk');
    var cancelBtn = overlay.querySelector('#brPdfPwdCancel');
    overlay.style.display = 'flex';
    input.value = '';
    try { input.focus(); } catch(e){}
    function cleanup(){ overlay.style.display = 'none'; okBtn.onclick = null; cancelBtn.onclick = null; input.onkeydown = null; }
    okBtn.onclick = function(){ var v = input.value; cleanup(); onSubmit(v); };
    cancelBtn.onclick = function(){ cleanup(); };
    input.onkeydown = function(e){ if (e.key === 'Enter'){ var v = input.value; cleanup(); onSubmit(v); } };
  }
  function brLoadEncrypted(password){
    var bookKey = brBookKey();
    if (!bookKey) return;
    if (typeof apiPost !== 'function'){ brShowPwd('未连接后端服务，无法解锁', brLoadEncrypted); return; }
    apiPost('/open_book_content', { book: bookKey, password: password || '' })
      .then(function(res){
        if (!res || res.success === false){
          brShowPwd('无法打开：' + ((res && res.error) || '未知错误'), brLoadEncrypted);
          return;
        }
        if (res.need_password){
          brShowPwd(res.error ? ('密码错误：' + res.error) : '请输入PDF密码', brLoadEncrypted);
          return;
        }
        var content = document.getElementById('content');
        if (content){
          content.innerHTML = res.html || '<p>无法提取内容</p>';
          var msg = document.querySelector('.br-encrypted-msg');
          if (msg && msg.parentNode) msg.parentNode.removeChild(msg);
          if (typeof generateTOC === 'function') generateTOC();
          if (typeof initSpeech === 'function') initSpeech();
          if (typeof initMinimap === 'function') initMinimap();
        }
      })
      .catch(function(){ brShowPwd('网络错误，请重试', brLoadEncrypted); });
  }
  function brInitEncrypted(){
    if (!document.getElementById('br-encrypted-book')) return;
    var run = function(){ setTimeout(brLoadEncrypted, 700); };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', run);
    else run();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', brInitEncrypted);
  else brInitEncrypted();
})();
"""

# 全局字典，保存服务器对象以防止被垃圾回收
_active_servers: Dict[str, Dict[str, Any]] = {}


# ============================================================================
# 浏览器阅读器增强功能（注入到生成的 HTML 中）
# 使用普通（非 f-string）字符串，避免与大模板的 {{ }} 转义冲突。
# ============================================================================

EXTRA_READER_CSS = r"""
/* 嵌入统一外壳时隐藏旧工具栏，避免两套 UI 重复；可通过“旧版工具栏”按钮临时显示 */
body.br-shell-embedded #toolbar,
body.br-shell-embedded #toolbarToggleContainer,
body.br-shell-embedded #brEditFab { display: none !important; }
body.br-shell-embedded.br-legacy-toolbar #toolbar,
body.br-shell-embedded.br-legacy-toolbar #toolbarToggleContainer { display: flex !important; }

/* === 浏览器阅读器增强功能样式 === */
#readingProgressBar {
  position: fixed; top: 0; left: 0; height: 3px; width: 0%;
  background: linear-gradient(90deg, #4facfe, #00f2fe);
  z-index: 10000; transition: width 0.2s ease; pointer-events: none;
}
.reader-selection-toolbar {
  position: fixed; z-index: 10001; display: none;
  background: #2b2b2b; border-radius: 8px; padding: 4px; gap: 2px;
}
.reader-selection-toolbar button {
  background: transparent; color: #eee; border: none; cursor: pointer;
  padding: 6px 10px; font-size: 13px; border-radius: 5px;
}
.reader-selection-toolbar button:hover { background: rgba(255,255,255,0.15); }
.translation-bubble {
  position: fixed; z-index: 10002; max-width: 320px; display: none;
  background: #fff; color: #222; border: 1px solid #ddd; border-radius: 8px;
  padding: 10px 12px; box-shadow: 0 6px 20px rgba(0,0,0,0.25); font-size: 14px; line-height: 1.5;
}
.translation-bubble .tb-original { color: #888; font-size: 12px; margin-bottom: 4px; word-break: break-all; }
.translation-bubble .tb-translated { font-weight: 500; word-break: break-all; }
.translation-bubble .tb-close { position: absolute; top: 4px; right: 8px; cursor: pointer; color: #999; font-size: 16px; }
.translation-bubble .tb-loading { color: #888; }
.translation-bubble .tb-add-vocab {{
  margin-top: 8px; display: inline-block; padding: 4px 10px;
  background: #2e7d32; color: #fff; border: none; border-radius: 5px;
  cursor: pointer; font-size: 12px;
}}
.translation-bubble .tb-add-vocab:hover {{ background: #256528; }}
.image-zoom-overlay {
  position: fixed; inset: 0; background: rgba(0,0,0,0.85); z-index: 10003;
  display: none; align-items: center; justify-content: center; cursor: zoom-out;
}
.image-zoom-overlay img { max-width: 92%; max-height: 92%; box-shadow: 0 0 30px rgba(0,0,0,0.6); }
.speech-active { background: rgba(79,172,254,0.20) !important; border-radius: 4px; box-shadow: 0 0 0 2px rgba(79,172,254,0.5) !important; }
.speech-sentence { transition: background 0.15s; border-radius: 3px; }
.reader-extra-bar { display: flex; flex-wrap: wrap; gap: 6px; margin: 8px 0; }
.reader-extra-bar button {
  background: #4facfe; color: #fff; border: none; border-radius: 5px;
  padding: 5px 10px; font-size: 12px; cursor: pointer;
}
.reader-extra-bar button.secondary { background: #888; }
.search-options { display: flex; align-items: center; gap: 10px; margin-top: 6px; font-size: 12px; color: inherit; }
.reader-import-input { display: none; }
.search-container { flex-wrap: wrap; align-items: flex-start; max-width: 360px; }
.search-results { width: 100%; max-height: 320px; overflow-y: auto; margin-top: 8px;
  background: rgba(255,255,255,0.98); color: #222; border: 1px solid rgba(128,128,128,0.3);
  border-radius: 6px; padding: 4px; box-shadow: 0 4px 12px rgba(0,0,0,0.15); display: none; }
.search-results.show { display: block; }
.search-result-item { padding: 7px 9px; border-radius: 4px; cursor: pointer; font-size: 13px;
  line-height: 1.5; border-bottom: 1px solid rgba(128,128,128,0.12); }
.search-result-item:last-child { border-bottom: none; }
.search-result-item:hover { background: rgba(79,172,254,0.15); }
.search-result-item.active { background: rgba(79,172,254,0.32); }
.search-result-item .idx { color: #999; font-size: 11px; margin-right: 6px; }
.search-result-item .snip b { color: #e53935; font-weight: 600; }
.search-result-empty { padding: 10px; color: #888; font-size: 12px; }
.search-mark { background: yellow; color: inherit; border-radius: 2px; padding: 0 1px; }
"""

EXTRA_READER_HTML = r"""
<!-- 浏览器阅读器锁屏遮罩 -->
<div id="brLockScreen">
  <div class="br-title">🔒 已锁屏</div>
  <div class="br-clock"><span id="brClockHMS">00:00:00</span></div>
  <div class="br-date" id="brLockDate"></div>
  <div class="br-pwd-wrap">
    <div class="br-pwd-row">
      <input type="password" class="br-pwd" id="brLockPwd" placeholder="请输入锁屏密码" autocomplete="off" />
      <button type="button" class="br-eye" id="brLockEye" title="显示/隐藏密码" aria-label="显示或隐藏密码">
        <svg class="br-eye-open" viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-7 11-7 11 7 11 7-4 7-11 7-11-7-11-7z"/><circle cx="12" cy="12" r="3"/></svg>
        <svg class="br-eye-off" viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/></svg>
      </button>
    </div>
    <button class="br-unlock-btn" id="brUnlockBtn">解锁</button>
    <div class="br-msg" id="brLockMsg"></div>
  </div>
</div>

<!-- 设置锁屏密码弹窗 -->
<div id="brSetPwdModal">
  <div class="br-modal">
    <h3>设置锁屏密码</h3>
    <div class="br-pwd-row">
      <input type="password" id="brSetPwd1" placeholder="输入锁屏密码" autocomplete="off" />
      <button type="button" class="br-eye" id="brSetPwdEye" title="显示/隐藏密码" aria-label="显示或隐藏密码">
        <svg class="br-eye-open" viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-7 11-7 11 7 11 7-4 7-11 7-11-7-11-7z"/><circle cx="12" cy="12" r="3"/></svg>
        <svg class="br-eye-off" viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/></svg>
      </button>
    </div>
    <div class="br-modal-msg" id="brSetPwdMsg"></div>
    <div class="br-modal-btns">
      <button class="br-cancel" id="brSetPwdCancel">取消</button>
      <button class="br-ok" id="brSetPwdOk">确定</button>
    </div>
  </div>
</div>

<!-- 浮动锁屏按钮 -->
<button id="brLockFab" title="锁屏 (按 L 键)">🔒 锁屏</button>
"""

EXTRA_READER_JS = r"""
/* === 浏览器阅读器增强功能 JS === */
(function(){
  'use strict';

  var BOOK = (typeof BOOK_ID !== 'undefined' && BOOK_ID) ? BOOK_ID : (document.title || 'book');

  function getApiBase() {
    var u = (typeof SAVE_PROGRESS_URL !== 'undefined') ? SAVE_PROGRESS_URL : '';
    if (u) return u.replace(/\/save_progress$/, '');
    return '';
  }
  function apiPost(path, data, queueKind, queueIdKey) {
    var base = getApiBase();
    if (!base) return Promise.resolve(null);
    var headers = {'Content-Type':'application/json'};
    if (READER_SECRET) headers['X-API-Key'] = READER_SECRET;
    /* P6.7：标注/生词等可补传的写操作在离线或网络异常时写入共享待传队列。*/
    var offline = (typeof isBackendOnline !== 'undefined') && !isBackendOnline;
    function enqueueOffline() {
      if (!queueKind || !window.BRSyncQueue) return false;
      var bookKey = window.__BR_BOOK_KEY__ || window.__BR_ACTIVE_BOOK_KEY__ || BOOK;
      window.BRSyncQueue.enqueueRequest(queueKind, bookKey, base + path, headers, data,
                                        undefined, queueIdKey);
      window.BRSyncQueue.notify('已本地保存，待同步');
      return true;
    }
    if (offline) {
      return Promise.resolve(enqueueOffline() ? {success: false, queued: true} : null);
    }
    return fetch(base + path, { method:'POST', headers:headers, body: JSON.stringify(data) })
      .then(function(r){ return r.json(); })
      .catch(function(){
        return enqueueOffline() ? {success: false, queued: true} : null;
      });
  }
  function apiGet(path) {
    var base = getApiBase();
    if (!base) return Promise.resolve(null);
    var headers = {'Content-Type':'application/json'};
    if (READER_SECRET) headers['X-API-Key'] = READER_SECRET;
    return fetch(base + path, { method:'GET', headers:headers })
      .then(function(r){ return r.json(); }).catch(function(){ return null; });
  }
  // 暴露到 window，供不同作用域的模块（如生词本）调用
  window.apiPost = apiPost;
  window.apiGet = apiGet;
  function getContentEl(){ return document.getElementById('content'); }
  window.getContentEl = getContentEl;
  function notify(msg){ if (typeof showNotification==='function') showNotification(msg); else alert(msg); }

  /* ---------- 顶部阅读进度条 ---------- */
  var progressBar = document.createElement('div');
  progressBar.id = 'readingProgressBar';
  document.body.appendChild(progressBar);
  function updateProgressBar(){
    var h = document.documentElement.scrollHeight - window.innerHeight;
    var pct = h > 0 ? (window.scrollY / h) * 100 : 0;
    progressBar.style.width = pct + '%';
  }
  var progressBarScrollTimer = null;
  window.addEventListener('scroll', function(){
    if (progressBarScrollTimer !== null) return;
    progressBarScrollTimer = setTimeout(function(){
      progressBarScrollTimer = null;
      updateProgressBar();
    }, 80);
  }, { passive:true });
  window.addEventListener('resize', updateProgressBar);
  updateProgressBar();

  /* ---------- 朗读：按句高亮 + 自动跟随 ---------- */
  var _origStopSpeech = (typeof stopSpeech === 'function') ? stopSpeech : function(){};
  window.stopSpeech = function(){
    var els = document.querySelectorAll('.speech-active');
    for (var i=0;i<els.length;i++){ els[i].classList.remove('speech-active'); }
    _origStopSpeech();
  };
  function ensureVisible(el){
    // 分页模式：滚动无效（内容为分页克隆），改为翻到包含该句的页面
    if (typeof isPaginationMode !== 'undefined' && isPaginationMode) {
      if (typeof pages !== 'undefined' && pages && pages.length) {
        var txt = (el.textContent || '').trim().slice(0, 50);
        if (txt) {
          for (var i = 0; i < pages.length; i++) {
            if (pages[i] && pages[i].textContent && pages[i].textContent.indexOf(txt) >= 0) {
              if (i !== currentPageIndex && typeof showPage === 'function') {
                showPage(i);
              }
              break;
            }
          }
        }
      }
      return;
    }
    // 滚动模式：仅做最小位移，把当前句保持在视口 20%~80% 舒适区，避免大跳
    var r = el.getBoundingClientRect();
    var vh = window.innerHeight;
    var topBand = vh * 0.2;
    var bottomBand = vh * 0.8;
    if (r.top < topBand) {
      window.scrollBy({ top: r.top - topBand, behavior: 'smooth' });
    } else if (r.bottom > bottomBand) {
      window.scrollBy({ top: r.bottom - bottomBand, behavior: 'smooth' });
    }
  }
  function speakParagraphBySentence(paragraph, text, onDone){
    var parts = text.split(/(?<=[。！？!?；;\.\n])/).map(function(s){return s.trim();}).filter(function(s){return s.length>0;});
    if (parts.length <= 1 || paragraph.querySelector('.highlight')) {
      paragraph.classList.add('speech-active');
      speakText(text, function(){ paragraph.classList.remove('speech-active'); onDone(); });
      return;
    }
    var originalHTML = paragraph.innerHTML;
    paragraph.innerHTML = '';
    var spans = parts.map(function(p){
      var s = document.createElement('span');
      s.className = 'speech-sentence';
      s.textContent = p;
      paragraph.appendChild(s);
      return s;
    });
    var idx = 0;
    (function next(){
      if (idx >= spans.length){ paragraph.innerHTML = originalHTML; onDone(); return; }
      var sp = spans[idx];
      sp.classList.add('speech-active');
      ensureVisible(sp);
      speakText(sp.textContent, function(){ sp.classList.remove('speech-active'); idx++; next(); });
    })();
  }
  window.speakText = speakText;
  window.speakCurrentParagraph = function(){
    if (typeof paragraphs === 'undefined' || currentParagraphIndex >= paragraphs.length) { stopSpeech(); notify('朗读完成'); return; }
    var paragraph = paragraphs[currentParagraphIndex];
    var text = paragraph.textContent.trim();
    if (!text) { currentParagraphIndex++; speakCurrentParagraph(); return; }
    var statusDisplay = document.getElementById('speechStatus');
    if (statusDisplay) statusDisplay.textContent = '段落 ' + (currentParagraphIndex+1) + '/' + paragraphs.length;
    speakParagraphBySentence(paragraph, text, function(){ currentParagraphIndex++; setTimeout(speakCurrentParagraph, 400); });
  };

  /* ---------- 划词浮动工具条 ---------- */
  var selToolbar = document.createElement('div');
  selToolbar.className = 'reader-selection-toolbar';
  selToolbar.innerHTML = '<button data-act="highlight">高亮</button>' +
    '<button data-act="note">笔记</button>' +
    '<button data-act="copy">复制</button>' +
    '<button data-act="cite">引用</button>' +
    '<button data-act="translate">翻译</button>' +
    '<button data-act="search">搜索</button>' +
    '<button data-act="vocab">生词</button>';
  document.body.appendChild(selToolbar);
  selToolbar.addEventListener('mousedown', function(e){ e.preventDefault(); });
  selToolbar.addEventListener('click', function(e){
    e.stopPropagation();
    var act = e.target.getAttribute('data-act'); if(!act) return;
    var sel = window.getSelection();
    var txt = sel ? sel.toString().trim() : '';
    if (act === 'highlight') { if (typeof addHighlight==='function') addHighlight(); }
    else if (act === 'note') { if (txt) addNoteFromSelection(txt); }
    else if (act === 'copy') { if (txt) copyText(txt); }
    else if (act === 'cite') { if (txt) copyCitation(txt); }
    else if (act === 'translate') { if (txt) translateAndShow(txt, selToolbar); }
    else if (act === 'search') { if (txt) doSearchFromText(txt); }
    else if (act === 'vocab') { if (txt) addVocabFromSelection(txt); }
    hideSelToolbar();
  });
  function showSelToolbar(){
    var sel = window.getSelection();
    if (!sel || sel.isCollapsed || !sel.toString().trim()) { hideSelToolbar(); return; }
    var range = sel.getRangeAt(0);
    var rect = range.getBoundingClientRect();
    var content = getContentEl();
    if (content && !content.contains(range.commonAncestorContainer)) { hideSelToolbar(); return; }
    selToolbar.style.display = 'flex';
    var top = rect.top - 44; if (top < 5) top = rect.bottom + 8;
    selToolbar.style.left = Math.max(5, rect.left) + 'px';
    selToolbar.style.top = top + 'px';
  }
  function hideSelToolbar(){ selToolbar.style.display = 'none'; }
  document.addEventListener('mouseup', function(e){
    if (selToolbar.contains(e.target)) return;
    setTimeout(showSelToolbar, 10);
  });
  document.addEventListener('scroll', hideSelToolbar, { passive:true });
  document.addEventListener('mousedown', function(e){ if (!selToolbar.contains(e.target)) hideSelToolbar(); });

  function copyText(txt){
    if (navigator.clipboard && navigator.clipboard.writeText) { navigator.clipboard.writeText(txt).then(function(){ notify('已复制'); }, function(){ fallbackCopy(txt); }); }
    else fallbackCopy(txt);
  }
  function fallbackCopy(txt){
    var ta=document.createElement('textarea'); ta.value=txt; document.body.appendChild(ta); ta.select();
    try { document.execCommand('copy'); notify('已复制'); } catch(e){ notify('复制失败'); }
    document.body.removeChild(ta);
  }
  function copyCitation(txt){
    var pos = Math.floor(window.scrollY);
    var cite = '“' + txt + '” —— 《' + BOOK + '》 位置' + pos;
    copyText(cite);
  }
  function addNoteFromSelection(txt){
    var sel = window.getSelection();
    if (!sel || sel.rangeCount === 0) { notify('未选中文本'); return; }
    var range = sel.getRangeAt(0).cloneRange();
    var rect = range.getBoundingClientRect();
    if (typeof openNoteEditor === 'function') { openNoteEditor(range, rect, txt); }
    else if (typeof notes !== 'undefined') {
      var note = { id: Date.now(), quote: txt, text: '', position: Math.floor(window.scrollY), time: new Date().toLocaleString() };
      try { notes.push(note); saveBookArr('reader_notes', notes); } catch(e){}
      if (typeof updateNotesList==='function') updateNotesList();
      scheduleAnnotationSync();
    }
  }
  function doSearchFromText(txt){
    var inp = document.getElementById('searchInput');
    if (inp){ inp.value = txt; }
    if (typeof searchText==='function') searchText();
  }

  /* ---------- 翻译（复用系统翻译服务） ---------- */
  var transBubble = document.createElement('div');
  transBubble.className = 'translation-bubble';
  document.body.appendChild(transBubble);
  function translateAndShow(text, anchorEl){
    var rect = anchorEl ? anchorEl.getBoundingClientRect() : {left: window.innerWidth/2, top: window.innerHeight/2, bottom: window.innerHeight/2};
    transBubble.innerHTML = '<span class="tb-close" onclick="this.parentNode.style.display=\'none\'">×</span>' +
      '<div class="tb-original"></div><div class="tb-translated tb-loading">翻译中...</div>' +
      '<button class="tb-add-vocab">' + t('browser_reader.vocab_add') + '</button>';
    transBubble.querySelector('.tb-original').textContent = text;
    const vb = transBubble.querySelector('.tb-add-vocab');
    if (vb) vb.addEventListener('click', function() {{
        const oEl = transBubble.querySelector('.tb-original');
        const tEl = transBubble.querySelector('.tb-translated');
        const word = oEl ? oEl.textContent.trim() : '';
        if (!word) {{ showNotification(t('browser_reader.vocab_empty')); return; }}
        let translation = tEl ? tEl.textContent.trim() : '';
        // 译文尚未就绪或失败时只记录原文
        if (!translation || translation.indexOf('翻译中') === 0 || translation.indexOf('翻译失败') === 0) {{
            translation = '';
        }}
        addVocabFromTranslation(word, translation);
    }});
    transBubble.style.display = 'block';
    var left = Math.max(5, rect.left);
    var top = (rect.top - 140 < 5) ? (rect.bottom + 10) : (rect.top - 140);
    transBubble.style.left = left + 'px';
    transBubble.style.top = top + 'px';
    apiPost('/translate', { text: text, target_lang: 'zh', source_lang: 'auto' }).then(function(res){
      var out = (res && res.success) ? res.translated_text : ('翻译失败：' + ((res&&res.error)||'未连接后端'));
      var tEl = transBubble.querySelector('.tb-translated');
      if (tEl){ tEl.classList.remove('tb-loading'); tEl.textContent = out; }
    });
  }
  document.addEventListener('dblclick', function(e){
    var content = getContentEl();
    if (!content || !content.contains(e.target)) return;
    var sel = window.getSelection();
    var txt = sel ? sel.toString().trim() : '';
    if (txt && txt.length <= 60) { translateAndShow(txt, { left: e.clientX, top: e.clientY, bottom: e.clientY }); }
  });

  /* ---------- 标注同步 + 导出/导入 ---------- */
  var _syncTimer = null;
  function scheduleAnnotationSync(){
    if (_syncTimer) clearTimeout(_syncTimer);
    _syncTimer = setTimeout(syncAnnotationsToCloud, 1500);
  }
  function collectAnnotations(){
    return {
      highlights: loadBookArr('reader_highlights'),
      notes: loadBookArr('reader_notes'),
      bookmarks: loadBookArr('reader_bookmarks')
    };
  }
  function syncAnnotationsToCloud(){
    if (!getApiBase()) { notify('未连接后端，无法同步'); return; }
    var data = collectAnnotations(); data.book_id = BOOK;
    apiPost('/save_annotations', data, 'annotations').then(function(res){
      if (res && res.success) notify('标注已同步到云端');
      else if (!(res && res.queued)) notify('同步失败');
    });
  }
  function loadAnnotationsFromCloud(){
    if (!getApiBase()) { notify('未连接后端'); return; }
    apiGet('/load_annotations?book_id=' + encodeURIComponent(BOOK)).then(function(res){
      if (res && res.success) { mergeAnnotations(res); notify('已从云端拉取标注'); }
      else notify('拉取失败');
    });
  }
  function mergeAnnotations(res){
    try {
      var hl = res.highlights||[], nt = res.notes||[], bm = res.bookmarks||[];
      var cur = collectAnnotations();
      function merge(arr, key){ var m={}; arr.concat(cur[key]).forEach(function(x){ if(x&&x.id!=null) m[x.id]=x; }); return Object.keys(m).map(function(k){return m[k];}); }
      saveBookArr('reader_highlights', merge(hl,'highlights'));
      saveBookArr('reader_notes', merge(nt,'notes'));
      saveBookArr('reader_bookmarks', merge(bm,'bookmarks'));
      if (typeof updateHighlightsList==='function') updateHighlightsList();
      if (typeof updateNotesList==='function') updateNotesList();
      if (typeof updateBookmarksList==='function') updateBookmarksList();
    } catch(e){ notify('合并标注出错'); }
  }
  function exportAnnotations(){
    var data = collectAnnotations();
    var blob = new Blob([JSON.stringify(data, null, 2)], { type:'application/json' });
    var a = document.createElement('a');
    a.href = URL.createObjectURL(blob); a.download = BOOK + '_标注.json';
    document.body.appendChild(a); a.click(); document.body.removeChild(a);
    notify('已导出标注 JSON');
  }
  function exportAnnotationsMarkdown(){
    var d = collectAnnotations();
    var md = '# 《' + BOOK + '》 阅读标注\n\n';
    md += '## 高亮\n';
    d.highlights.forEach(function(h){ md += '- ' + (h.text||'') + '  (位置' + (h.position||0) + ')\n'; });
    md += '\n## 笔记\n';
    d.notes.forEach(function(n){ md += '- ' + (n.text||'') + (n.quote? '  （批注于：“' + n.quote + '”）':'') + '\n'; });
    md += '\n## 书签\n';
    d.bookmarks.forEach(function(b){ md += '- ' + (b.name||'书签') + '  (位置' + (b.position||0) + ')\n'; });
    var blob = new Blob([md], { type:'text/markdown' });
    var a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = BOOK + '_标注.md';
    document.body.appendChild(a); a.click(); document.body.removeChild(a);
    notify('已导出标注 Markdown');
  }
  function importAnnotations(file){
    var reader = new FileReader();
    reader.onload = function(){
      try {
        var obj = JSON.parse(reader.result);
        if (obj && (obj.highlights||obj.notes||obj.bookmarks)) mergeAnnotations(obj);
        else notify('文件格式不正确');
      } catch(e){ notify('导入失败：解析错误'); }
    };
    reader.readAsText(file);
  }
  if (typeof addHighlight==='function'){ var _oah=addHighlight; window.addHighlight=function(){ _oah(); scheduleAnnotationSync(); }; }
  if (typeof deleteHighlight==='function'){ var _odh=deleteHighlight; window.deleteHighlight=function(id){ _odh(id); scheduleAnnotationSync(); }; }
  if (typeof addNote==='function'){ var _oan=addNote; window.addNote=function(){ _oan(); scheduleAnnotationSync(); }; }
  if (typeof deleteNote==='function'){ var _odn=deleteNote; window.deleteNote=function(id){ _odn(id); scheduleAnnotationSync(); }; }
  window.syncAnnotationsToCloud = syncAnnotationsToCloud;
  window.loadAnnotationsFromCloud = loadAnnotationsFromCloud;
  window.exportAnnotations = exportAnnotations;
  window.exportAnnotationsMarkdown = exportAnnotationsMarkdown;
  window.importAnnotations = importAnnotations;
  window.scheduleAnnotationSync = scheduleAnnotationSync;

  /* ---------- 书签增强：命名 + 统一到列表 ---------- */
  window.addBookmark = function(){
    if (typeof checkPermission==='function' && !checkPermission('bookmark.write')) return;
    var name = window.prompt('书签名称（可留空）:', '');
    if (name === null) return;
    var saved = loadBookArr('reader_bookmarks');
    var bm = { id: Date.now(), name: name || ('书签' + (saved.length+1)), position: Math.floor(window.scrollY), time: Date.now() };
    saved.push(bm); saveBookArr('reader_bookmarks', saved);
    if (typeof updateBookmarksList==='function') updateBookmarksList();
    scheduleAnnotationSync();
    notify('书签已添加：' + bm.name);
  };
  window.updateBookmarksList = function(){
    var list = document.getElementById('bookmarksList'); if(!list) return;
    var saved = loadBookArr('reader_bookmarks');
    list.innerHTML = '';
    saved.forEach(function(bm, index){
      var item = document.createElement('div'); item.className='note-item';
      var name = bm.name || ('书签'+(index+1));
      var tstr = new Date(bm.time).toLocaleString();
      item.innerHTML = '<span class="note-delete" onclick="deleteBookmark(' + bm.id + ')">×</span>' +
        '<div class="note-text">' + name + '</div>' +
        '<div class="note-time">' + tstr + ' · 位置' + bm.position + 'px</div>';
      item.onclick = function(e){ if(e.target.className!=='note-delete'){ window.scrollTo({top:bm.position, behavior:'smooth'}); } };
      list.appendChild(item);
    });
  };
  window.toggleBookmark = function(){
    var btn = document.getElementById('bookmarkBtn');
    var pos = Math.floor(window.scrollY);
    var saved = loadBookArr('reader_bookmarks');
    var existing = saved.find(function(b){ return Math.abs((b.position||0) - pos) < 10; });
    if (existing){
      var filtered = saved.filter(function(b){ return b.id !== existing.id; });
      saveBookArr('reader_bookmarks', filtered);
      if (btn) btn.classList.remove('bookmarked');
      notify('书签已移除');
    } else {
      var bm = { id: Date.now(), name: '书签'+(saved.length+1), position: pos, time: Date.now() };
      saved.push(bm); saveBookArr('reader_bookmarks', saved);
      if (btn) btn.classList.add('bookmarked');
      notify('书签已添加');
    }
    if (typeof updateBookmarksList==='function') updateBookmarksList();
    scheduleAnnotationSync();
  };
  (function(){
    try {
      var btn = document.getElementById('bookmarkBtn'); if(!btn) return;
      var pos = Math.floor(window.scrollY);
      var saved = loadBookArr('reader_bookmarks');
      if (saved.some(function(b){ return Math.abs((b.position||0)-pos)<10; })) btn.classList.add('bookmarked');
    } catch(e){}
  })();

  /* ---------- 搜索选项（区分大小写 / 正则） ---------- */
  window.searchText = function(){
    var q = document.getElementById('searchInput').value.trim();
    if (!q) return;
    var content = getContentEl(); if(!content) return;
    if (typeof clearSearchHighlights === 'function') clearSearchHighlights();
    var caseSensitive = document.getElementById('searchCase') ? document.getElementById('searchCase').checked : false;
    var useRegex = document.getElementById('searchRegex') ? document.getElementById('searchRegex').checked : false;
    var flags = caseSensitive ? 'g' : 'gi';
    var pattern;
    try { pattern = useRegex ? new RegExp(q, flags) : new RegExp(q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), flags); }
    catch(e){ notify('正则表达式无效'); return; }
    var walker = document.createTreeWalker(content, NodeFilter.SHOW_TEXT, null, false);
    var nodes=[]; var node; while((node=walker.nextNode())){ if(pattern.test(node.textContent)) nodes.push(node); }
    searchResults = [];
    nodes.forEach(function(n){
      var span=document.createElement('span');
      try { span.innerHTML = n.textContent.replace(pattern, '<mark style="background:yellow;padding:0 2px;">$&</mark>'); }
      catch(e){ span.textContent = n.textContent; }
      n.parentNode.replaceChild(span, n);
      searchResults.push(span);
    });
    var cnt = document.getElementById('searchCount');
    if (cnt) cnt.textContent = '找到 ' + searchResults.length + ' 个结果';
    currentSearchIndex = 0;
    if (searchResults.length>0 && typeof highlightSearchResult==='function') highlightSearchResult(0);
  };

  /* ---------- 高亮间跳转 ---------- */
  function jumpToHighlight(dir){
    var marks = Array.prototype.slice.call(document.querySelectorAll('#content .highlight'));
    if (!marks.length) { notify('没有高亮'); return; }
    var y = window.scrollY, best=null, bestDist=Infinity;
    marks.forEach(function(m){
      var top = m.getBoundingClientRect().top + window.scrollY;
      var d = dir>0 ? (top - y) : (y - top);
      if (d > 0 && d < bestDist){ bestDist=d; best=top; }
    });
    if (best===null){ best = dir>0 ? marks[0].getBoundingClientRect().top+window.scrollY : marks[marks.length-1].getBoundingClientRect().top+window.scrollY; }
    window.scrollTo({ top: best-100, behavior:'smooth' });
  }
  document.addEventListener('keydown', function(e){
    if (isEditableTarget(e)) return;
    if (e.key===']'){ jumpToHighlight(1); }
    else if (e.key==='['){ jumpToHighlight(-1); }
  });

  /* ---------- 图片点击放大 ---------- */
  document.addEventListener('click', function(e){
    if (e.target && e.target.tagName==='IMG' && getContentEl() && getContentEl().contains(e.target)){
      var overlay = document.getElementById('imageZoomOverlay');
      if (!overlay){ overlay=document.createElement('div'); overlay.id='imageZoomOverlay'; overlay.className='image-zoom-overlay';
        overlay.innerHTML='<img src="" alt="zoom">'; overlay.addEventListener('click', function(){ overlay.style.display='none'; });
        document.body.appendChild(overlay); }
      overlay.querySelector('img').src = e.target.src;
      overlay.style.display='flex';
    }
    // iframe 内点击不会冒泡到父文档：通知外壳收起自动展开的顶部菜单栏
    try {
      if (window.parent !== window) {
        window.parent.postMessage({ source: 'br-reader', type: 'reader-click' }, '*');
      }
    } catch(e) {}
  });

  /* ---------- 自定义字体上传 ---------- */
  function setupCustomFont(){
    var panel = document.getElementById('fontSettingsPanel'); if(!panel) return;
    if (document.getElementById('customFontInput')) return;
    var wrap = document.createElement('div'); wrap.className='setting-item';
    var label = document.createElement('label'); label.textContent='自定义字体'; wrap.appendChild(label);
    var inp = document.createElement('input'); inp.type='file'; inp.accept='.ttf,.otf,.woff,.woff2'; inp.id='customFontInput'; inp.style.marginLeft='8px';
    inp.addEventListener('change', function(){
      var f = inp.files[0]; if(!f) return;
      var reader=new FileReader();
      reader.onload=function(){
        var fname='CustomFont_'+Date.now();
        var fmt = f.name.endsWith('.woff2')?'woff2':(f.name.endsWith('.woff')?'woff':'truetype');
        var s=document.createElement('style');
        s.textContent='@font-face{font-family:"'+fname+'";src:url('+reader.result+') format("'+fmt+'");}';
        document.head.appendChild(s);
        document.body.style.fontFamily='"'+fname+'", serif';
        var sel=document.getElementById('fontFamilySelect');
        if(sel){ var o=document.createElement('option'); o.value=fname; o.textContent='自定义：'+f.name; sel.appendChild(o); sel.value=fname; }
        notify('已应用自定义字体');
      };
      reader.readAsDataURL(f);
    });
    wrap.appendChild(inp);
    var actions = panel.querySelector('.setting-actions');
    var content = panel.querySelector('.settings-content');
    if (actions) content.insertBefore(wrap, actions); else content.appendChild(wrap);
  }

  /* ---------- 打印 / 导出 PDF ---------- */
  function setupPrintButton(){
    var tb = document.getElementById('toolbar'); if(!tb) return;
    if (document.getElementById('printPdfBtn')) return;
    var btn=document.createElement('button'); btn.id='printPdfBtn'; btn.textContent='打印/PDF';
    btn.onclick=function(){ window.print(); };
    tb.appendChild(btn);
  }

  /* ---------- 笔记面板：同步/导出/导入 ---------- */
  function setupAnnotationBar(){
    var panel=document.getElementById('notesPanel'); if(!panel) return;
    if (document.getElementById('readerAnnoBar')) return;
    var bar=document.createElement('div'); bar.id='readerAnnoBar'; bar.className='reader-extra-bar';
    bar.innerHTML = '<button onclick="syncAnnotationsToCloud()">同步到云端</button>' +
      '<button class="secondary" onclick="loadAnnotationsFromCloud()">从云端拉取</button>' +
      '<button class="secondary" onclick="exportAnnotations()">导出JSON</button>' +
      '<button class="secondary" onclick="exportAnnotationsMarkdown()">导出MD</button>' +
      '<button class="secondary" onclick="document.getElementById(\'readerImportInput\').click()">导入</button>';
    var imp=document.createElement('input'); imp.type='file'; imp.id='readerImportInput'; imp.className='reader-import-input'; imp.accept='.json';
    imp.addEventListener('change', function(){ if(imp.files[0]) importAnnotations(imp.files[0]); });
    var content=panel.querySelector('.settings-content');
    content.insertBefore(bar, content.firstChild);
    content.appendChild(imp);
  }

  /* ---------- 搜索框选项 + 结果列表 ---------- */
  function setupSearchOptions(){
    var sc=document.getElementById('searchContainer'); if(!sc) return;
    if (document.getElementById('searchCase')) return;
    var opt=document.createElement('div'); opt.className='search-options';
    opt.innerHTML='<label><input type="checkbox" id="searchCase"> 区分大小写</label>' +
      '<label><input type="checkbox" id="searchRegex"> 正则</label>';
    sc.appendChild(opt);
    var rl=document.createElement('div'); rl.id='searchResults'; rl.className='search-results';
    sc.appendChild(rl);
  }

  function escapeRegExp(s){ return String(s).replace(/[.*+?^${}()|[\]\\]/g, '\\$&'); }

  var SEARCH_RESULT_PAGE_SIZE = 200;

  function buildSearchResultItem(meta, idx){
    var item = document.createElement('div');
    item.className = 'search-result-item';
    item.setAttribute('data-idx', idx);
    var idxSpan = document.createElement('span');
    idxSpan.className = 'idx';
    idxSpan.textContent = (idx + 1) + '.';
    var snip = document.createElement('span');
    snip.className = 'snip';
    snip.appendChild(document.createTextNode((meta.start>0?'…':'') + meta.pre));
    var b = document.createElement('b');
    b.textContent = meta.hit;
    snip.appendChild(b);
    snip.appendChild(document.createTextNode(meta.post + (meta.end<meta.textLength?'…':'')));
    item.appendChild(idxSpan);
    item.appendChild(snip);
    return item;
  }

  function renderSearchResultsBatch(list, untilIndex){
    if (!list) return;
    var matches = list.__searchMatches || [];
    var rendered = list.__searchRendered || 0;
    var end = Math.min(matches.length, Math.max(rendered, untilIndex + 1));
    if (end <= rendered) return;
    var frag = document.createDocumentFragment();
    for (var i = rendered; i < end; i++) frag.appendChild(buildSearchResultItem(matches[i], i));
    var more = list.querySelector('.search-result-more');
    if (more) list.insertBefore(frag, more); else list.appendChild(frag);
    list.__searchRendered = end;
    if (end < matches.length) {
      if (!more) {
        more = document.createElement('div');
        more.className = 'search-result-more';
        list.appendChild(more);
      }
      more.textContent = '继续滚动加载更多结果（已显示 ' + end + ' / ' + matches.length + '）';
    } else if (more && more.parentNode) {
      more.parentNode.removeChild(more);
    }
  }

  var _prevSearchIdx = -1;

  window.searchText = function(){
    var input = document.getElementById('searchInput');
    var q = input ? input.value.trim() : '';
    if (!q) return;
    var content = document.getElementById('content');
    if (!content) return;
    if (typeof clearSearchHighlights === 'function') clearSearchHighlights();
    var caseSensitive = !!(document.getElementById('searchCase') && document.getElementById('searchCase').checked);
    var useRegex = !!(document.getElementById('searchRegex') && document.getElementById('searchRegex').checked);
    var patternStr = useRegex ? q : escapeRegExp(q);
    var flags = caseSensitive ? 'g' : 'gi';
    var regex;
    try { regex = new RegExp(patternStr, flags); } catch(e){ notify('正则表达式无效'); return; }

    var walker = document.createTreeWalker(content, NodeFilter.SHOW_TEXT, null, false);
    var nodes = []; var n;
    while ((n = walker.nextNode())) {
      if (!n.parentNode) continue;
      var tag = n.parentNode.tagName;
      if (tag === 'MARK' || (n.parentNode.classList && n.parentNode.classList.contains('search-mark'))) continue;
      if (n.textContent && regex.test(n.textContent)) { nodes.push(n); regex.lastIndex = 0; }
    }

    searchResults = [];
    var list = document.getElementById('searchResults');
    var matchMeta = [];
    if (list) {
      list.innerHTML = '';
      list.__searchMatches = matchMeta;
      list.__searchRendered = 0;
      if (!list.__searchClickDelegated) {
        list.__searchClickDelegated = true;
        list.addEventListener('click', function(ev){
          var target = ev.target && ev.target.closest ? ev.target.closest('.search-result-item') : null;
          if (target && list.contains(target)) {
            var idx = parseInt(target.getAttribute('data-idx'), 10);
            if (!isNaN(idx)) gotoSearchResult(idx);
          }
        });
      }
      if (!list.__searchScrollDelegated) {
        list.__searchScrollDelegated = true;
        list.addEventListener('scroll', function(){
          if (list.scrollTop + list.clientHeight >= list.scrollHeight - 120) {
            renderSearchResultsBatch(list, (list.__searchRendered || 0) + SEARCH_RESULT_PAGE_SIZE - 1);
          }
        });
      }
    }

    var re2 = new RegExp(patternStr, flags);
    nodes.forEach(function(node){
      var text = node.textContent;
      var frag = document.createDocumentFragment();
      var last = 0, mm;
      re2.lastIndex = 0;
      while ((mm = re2.exec(text)) !== null) {
        var start = mm.index, end = mm.index + mm[0].length;
        if (start > last) frag.appendChild(document.createTextNode(text.slice(last, start)));
        var mark = document.createElement('mark');
        mark.className = 'search-mark';
        mark.textContent = mm[0];
        frag.appendChild(mark);
        searchResults.push(mark);
        if (list) {
          matchMeta.push({
            start: start, end: end, textLength: text.length,
            pre: text.substring(Math.max(0, start-18), start),
            hit: text.substring(start, end),
            post: text.substring(end, Math.min(text.length, end+18))
          });
        }
        last = end;
        if (mm.index === re2.lastIndex) re2.lastIndex++;
      }
      if (last < text.length) frag.appendChild(document.createTextNode(text.slice(last)));
      node.parentNode.replaceChild(frag, node);
    });
    if (list) renderSearchResultsBatch(list, SEARCH_RESULT_PAGE_SIZE - 1);

    if (list) list.classList.toggle('show', searchResults.length > 0);
    var cnt = document.getElementById('searchCount');
    if (cnt) cnt.textContent = '找到 ' + searchResults.length + ' 个结果';
    _prevSearchIdx = -1;
    currentSearchIndex = 0;
    if (searchResults.length > 0) {
      highlightSearchResult(0, { scroll: false });
    } else if (list) {
      list.innerHTML = '<div class="search-result-empty">未找到匹配内容</div>';
      list.classList.add('show');
    }
  };

  function gotoSearchResult(idx){
    if (!searchResults[idx]) return;
    highlightSearchResult(idx);
  }
  // 顶层搜索面板在另一个 script 作用域中通过 postMessage 调用本函数；
  // 只声明在 IIFE 内会让 Ctrl-F 可用但面板跳转报 ReferenceError。
  window.gotoSearchResult = gotoSearchResult;

  function updateActiveSearchItem(index){
    var list = document.getElementById('searchResults');
    if (!list) return;
    renderSearchResultsBatch(list, index);
    var items = list.querySelectorAll('.search-result-item');
    for (var i=0;i<items.length;i++){
      items[i].classList.toggle('active', items[i].getAttribute('data-idx') === String(index));
    }
    var active = list.querySelector('.search-result-item.active');
    if (active) {
      var top = active.offsetTop - list.offsetTop;
      var bottom = top + active.offsetHeight;
      if (top < list.scrollTop) list.scrollTop = top;
      else if (bottom > list.scrollTop + list.clientHeight) list.scrollTop = bottom - list.clientHeight;
    }
  }

  window.highlightSearchResult = function(index, options){
    if (_prevSearchIdx >= 0 && searchResults[_prevSearchIdx]) {
      searchResults[_prevSearchIdx].style.background = 'yellow';
    }
    var result = searchResults[index];
    if (!result) return;
    result.style.background = 'orange';
    if (!options || options.scroll !== false) {
      result.scrollIntoView({ behavior:'smooth', block:'center' });
    }
    _prevSearchIdx = index;
    currentSearchIndex = index;
    updateActiveSearchItem(index);
  };

  window.searchNext = function(){
    if (searchResults.length === 0) { if (typeof notify==='function') notify('没有搜索结果'); return; }
    var next = (currentSearchIndex + 1) % searchResults.length;
    highlightSearchResult(next);
  };

  /* ---------- 初始化 ---------- */
  function initReaderExtras(){
    setupCustomFont();
    setupPrintButton();
    setupAnnotationBar();
    setupSearchOptions();
    if (typeof reapplyAllNoteAnchors === 'function') reapplyAllNoteAnchors();
    if (typeof reapplyAllHighlights === 'function') reapplyAllHighlights();
  }
  if (document.readyState==='loading') document.addEventListener('DOMContentLoaded', initReaderExtras);
  else initReaderExtras();

})();
"""

def _load_terminal_reader_themes() -> Dict[str, Dict[str, str]]:
    """从终端阅读器的 .theme 文件加载主题，使浏览器阅读器与终端样式同步

    终端阅读器的全部主题都定义在 ``src/themes/data/*.theme``，
    浏览器阅读器复用同一份数据：既增加了可选主题数量，也保证了两端样式一致。
    返回 {主题名: 浏览器阅读器主题字典}。
    """
    merged: Dict[str, Dict[str, str]] = {}
    themes_dir = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "themes", "data")
    )
    if not os.path.isdir(themes_dir):
        return merged

    # 与内置阅读主题键冲突的名称（保留阅读优化版本，不被覆盖）
    reserved = {"light", "dark", "sepia", "matrix", "ocean", "forest", "warm", "purple", "custom"}

    reading_defaults = {
        "line_height": "1.8",
        "font_size": "18",
        "font_family": '"Georgia", "Microsoft YaHei", serif',
        "font_weight": "normal",
        "font_style": "normal",
        "text_decoration": "none",
        "letter_spacing": "0",
        "word_spacing": "0",
        "text_align": "justify",
        "width": "800px",
        "padding": "40px",
    }

    for filename in sorted(os.listdir(themes_dir)):
        if not filename.endswith(".theme"):
            continue
        path = os.path.join(themes_dir, filename)
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue

        name = data.get("name")
        if not name or name in reserved:
            continue

        dark = data.get("dark", True)
        background = (data.get("background") or "").strip()
        foreground = (data.get("foreground") or "").strip()
        primary = (data.get("primary") or foreground or "").strip()

        # 处理透明/空背景（玻璃、透明主题没有不透明底色）
        is_transparent = (
            not background
            or background.lower() in ("transparent", "none")
            or (background.startswith("#") and len(background) == 9 and background.endswith("00"))
        )
        if is_transparent:
            background = "#0e1116" if dark else "#f5f6f8"

        if not foreground:
            foreground = "#e0e0e0" if dark else "#333333"
        if not primary:
            primary = foreground

        display = data.get("display_name") or name

        theme = dict(reading_defaults)
        theme.update({
            "name": display,
            "background": background,
            "text": foreground,
            "title": primary,
        })
        merged[name] = theme

    return merged


def _merge_terminal_reader_themes_into(themes: Dict[str, Dict[str, str]]) -> None:
    """将终端阅读器主题合并进浏览器阅读器主题字典（就地修改）"""
    try:
        for _tname, _tdata in _load_terminal_reader_themes().items():
            if _tname not in themes:
                themes[_tname] = _tdata
    except Exception:
        logger.debug("合并终端阅读器主题失败", exc_info=True)


LOCK_SCREEN_CSS = r"""
/* === 浏览器阅读器锁屏功能样式 === */
html.br-locked #content { visibility: hidden !important; }
#brLockScreen {
  position: fixed; inset: 0; z-index: 100000; display: none;
  flex-direction: column; align-items: center; justify-content: center;
  background: #0d0f14; color: #e8eaf0; font-family: inherit;
}
html.br-locked #brLockScreen { display: flex !important; }
#brLockScreen .br-title { font-size: 18px; opacity: 0.85; margin-bottom: 26px; }
#brLockScreen .br-clock {
  font-size: 72px; font-weight: 700; letter-spacing: 3px; line-height: 1.1;
  font-variant-numeric: tabular-nums; text-shadow: 0 2px 14px rgba(0,0,0,0.5);
}
#brLockScreen .br-date { font-size: 15px; opacity: 0.6; margin-top: 6px; }
#brLockScreen .br-pwd-wrap {
  position: absolute; bottom: 12%; display: flex; flex-direction: column;
  align-items: center; gap: 10px; width: 90%; max-width: 380px;
}
#brLockScreen .br-pwd-row { width: 100%; }
#brLockScreen input.br-pwd {
  width: 100%; padding: 12px 44px 12px 16px; font-size: 16px; border-radius: 10px;
  border: 1px solid #2a2f3a; background: #161a22; color: #e8eaf0;
  outline: none; text-align: center;
}
#brLockScreen input.br-pwd:focus { border-color: #4facfe; }
#brLockScreen .br-unlock-btn {
  width: 100%; padding: 12px; font-size: 16px; border: none; border-radius: 10px;
  cursor: pointer; background: #4facfe; color: #fff; font-weight: 600;
}
#brLockScreen .br-unlock-btn:hover { background: #3a9fe8; }
#brLockScreen .br-msg { font-size: 13px; min-height: 18px; color: #ff6b6b; }

#brSetPwdModal {
  position: fixed; inset: 0; z-index: 100001; display: none;
  align-items: center; justify-content: center;
  background: rgba(13, 15, 20, 0.55);
  backdrop-filter: blur(18px);
  -webkit-backdrop-filter: blur(18px);
}
#brSetPwdModal.show { display: flex !important; }
#brSetPwdModal .br-modal {
  background: rgba(128,128,128,0.22); border: 1px solid rgba(128,128,128,0.3); border-radius: 14px; padding: 24px;
  width: 90%; max-width: 360px; display: flex; flex-direction: column; gap: 12px; color: var(--reader-text);
  box-shadow: 0 12px 36px rgba(0,0,0,0.35); backdrop-filter: blur(10px); -webkit-backdrop-filter: blur(10px);
}
#brSetPwdModal h3 { margin: 0; font-size: 18px; }
#brSetPwdModal .br-pwd-row { width: 100%; }
#brSetPwdModal input {
  padding: 10px 44px 10px 12px; border-radius: 8px; border: 1px solid rgba(128,128,128,0.3);
  background: rgba(128,128,128,0.08); color: var(--reader-text); font-size: 15px; outline: none;
}
#brSetPwdModal input:focus { border-color: #4facfe; }
#brSetPwdModal .br-modal-msg { font-size: 12px; min-height: 16px; color: #ff6b6b; }
#brSetPwdModal .br-modal-btns { display: flex; gap: 10px; }
#brSetPwdModal button {
  flex: 1; padding: 10px; border: none; border-radius: 8px; cursor: pointer; font-size: 15px;
}
#brSetPwdModal .br-ok { background: #4facfe; color: #fff; }
#brSetPwdModal .br-cancel { background: rgba(128,128,128,0.2); color: var(--reader-text); }
#brSetPwdModal .br-cancel:hover { background: rgba(128,128,128,0.32); }

.br-pwd-row { position: relative; display: flex; align-items: center; }
.br-pwd-row input { flex: 1; }
.br-eye {
  position: absolute; right: 8px; top: 50%; transform: translateY(-50%);
  display: flex; align-items: center; justify-content: center;
  width: 34px; height: 34px; padding: 0; border: none; background: transparent;
  color: #8a93a6; cursor: pointer; border-radius: 8px;
}
.br-eye:hover { color: #4facfe; background: rgba(255,255,255,0.06); }
.br-eye svg { display: block; }
.br-eye .br-eye-off { display: none; }
.br-eye.br-eye-on .br-eye-open { display: none; }
.br-eye.br-eye-on .br-eye-off { display: block; }

#brLockFab {
  position: fixed; left: 16px; bottom: 16px; z-index: 99999; display: block;
  background: transparent; color: inherit; border: 1px solid rgba(128,128,128,0.4); border-radius: 22px;
  padding: 9px 15px; font-size: 14px; cursor: pointer;
  box-shadow: 0 2px 6px rgba(0,0,0,0.15);
  transition: background 0.2s ease, color 0.2s ease;
}
#brLockFab:hover { background: rgba(79,172,254,0.9); color: #fff; }

/* 浏览器编辑器浮动按钮：外观与锁屏按钮保持一致（平日透明背景，hover 变换） */
#brEditFab {
  position: fixed; left: 16px; bottom: 72px; z-index: 2147483647; display: block;
  background: transparent; color: inherit; border: 1px solid rgba(128,128,128,0.4); border-radius: 24px;
  padding: 10px 18px; font-size: 14px; cursor: pointer;
  box-shadow: 0 2px 6px rgba(0,0,0,0.15);
  transition: background 0.2s ease, color 0.2s ease;
}
#brEditFab:hover { background: rgba(79,172,254,0.9); color: #fff; }
"""

LOCK_SCREEN_JS = r"""
/* === 浏览器阅读器锁屏功能 JS === */
(function(){
  'use strict';
  var BR_PREFIX = 'br_lock_v1::';
  function brKey(id){ return BR_PREFIX + (id || ''); }
  function brGet(id){
    try { return JSON.parse(localStorage.getItem(brKey(id)) || 'null'); }
    catch(e){ return null; }
  }
  // 大书加密后的密文可能超过 localStorage 配额（约 5MB）。先整体写入；
  // 配额不足时只保留轻量锁屏标记，密文改存 IndexedDB，避免静默失败。
  function brSave(id, data){
    try { localStorage.setItem(brKey(id), JSON.stringify({ locked: true, data: data })); return Promise.resolve(); }
    catch(e){}
    try { localStorage.setItem(brKey(id), JSON.stringify({ locked: true, data: '' })); } catch(e2) {}
    return brIDBPut(id, data);
  }
  function brOpenDB(){
    return new Promise(function(resolve, reject){
      if(!window.indexedDB){ reject(new Error('当前浏览器不支持 IndexedDB')); return; }
      var req = indexedDB.open('br_lock_v1_db', 1);
      req.onupgradeneeded = function(){ var db = req.result; if(!db.objectStoreNames.contains('blobs')) db.createObjectStore('blobs'); };
      req.onsuccess = function(){ resolve(req.result); };
      req.onerror = function(){ reject(req.error || new Error('无法打开本地数据库')); };
    });
  }
  function brIDBPut(id, data){
    return brOpenDB().then(function(db){
      return new Promise(function(resolve, reject){
        var tx = db.transaction('blobs', 'readwrite');
        tx.objectStore('blobs').put(data, id);
        tx.oncomplete = function(){ db.close(); resolve(); };
        tx.onerror = function(){ db.close(); reject(tx.error || new Error('写入本地数据库失败')); };
        tx.onabort = function(){ db.close(); reject(tx.error || new Error('写入本地数据库被中止')); };
      });
    });
  }
  function brIDBGet(id){
    return brOpenDB().then(function(db){
      return new Promise(function(resolve, reject){
        var tx = db.transaction('blobs', 'readonly');
        var req = tx.objectStore('blobs').get(id);
        req.onsuccess = function(){ db.close(); resolve(req.result || ''); };
        req.onerror = function(){ db.close(); reject(req.error || new Error('读取本地数据库失败')); };
      });
    });
  }
  function brIDBDel(id){
    return brOpenDB().then(function(db){
      return new Promise(function(resolve, reject){
        var tx = db.transaction('blobs', 'readwrite');
        tx.objectStore('blobs').delete(id);
        tx.oncomplete = function(){ db.close(); resolve(); };
        tx.onerror = function(){ db.close(); reject(tx.error || new Error('删除本地数据库记录失败')); };
      });
    });
  }
  function brClear(id){
    try { localStorage.removeItem(brKey(id)); } catch(e) {}
    brIDBDel(id).catch(function(){});
  }
  function brB64(bytes){
    var s=''; for (var i=0;i<bytes.length;i++) s+=String.fromCharCode(bytes[i]); return btoa(s);
  }
  function brBytes(b64){
    var bin=atob(b64), a=new Uint8Array(bin.length);
    for (var i=0;i<bin.length;i++) a[i]=bin.charCodeAt(i); return a;
  }
  function brEnc(str){ return new TextEncoder().encode(str); }
  function brDec(buf){ return new TextDecoder().decode(buf); }
  function brHasCrypto(){ return !!(window.crypto && window.crypto.subtle); }
  function brDerive(pwd, salt){
    return crypto.subtle.importKey('raw', brEnc(pwd), 'PBKDF2', false, ['deriveKey'])
      .then(function(km){
        return crypto.subtle.deriveKey(
          { name:'PBKDF2', salt:salt, iterations:100000, hash:'SHA-256' },
          km, { name:'AES-GCM', length:256 }, false, ['encrypt','decrypt']);
      });
  }
  function brEncrypt(content, pwd){
    var salt = crypto.getRandomValues(new Uint8Array(16));
    var iv = crypto.getRandomValues(new Uint8Array(12));
    return brDerive(pwd, salt).then(function(key){
      return crypto.subtle.encrypt({ name:'AES-GCM', iv:iv }, key, brEnc(content));
    }).then(function(ct){
      var c = new Uint8Array(ct);
      var out = new Uint8Array(salt.length + iv.length + c.length);
      out.set(salt,0); out.set(iv,salt.length); out.set(c, salt.length+iv.length);
      return brB64(out);
    });
  }
  function brDecrypt(b64, pwd){
    var all = brBytes(b64);
    var salt = all.slice(0,16), iv = all.slice(16,28), ct = all.slice(28);
    return brDerive(pwd, salt).then(function(key){
      return crypto.subtle.decrypt({ name:'AES-GCM', iv:iv }, key, ct);
    }).then(function(pt){ return brDec(pt); });
  }
  function brBookId(){
    if (window.__BR_BOOK_ID__ !== undefined) return window.__BR_BOOK_ID__;
    if (typeof BOOK_ID !== 'undefined') return BOOK_ID;
    return document.title || 'book';
  }
  var brTimer=null;
  var brSavedScroll=0;  // 锁屏前窗口滚动位置，解锁后恢复
  function brPad(n){ return (n<10?'0':'')+n; }
  function brClock(){
    var d=new Date();
    var hms=brPad(d.getHours())+':'+brPad(d.getMinutes())+':'+brPad(d.getSeconds());
    var e=document.getElementById('brClockHMS'); if(e) e.textContent=hms;
    var dt=document.getElementById('brLockDate');
    if(dt) dt.textContent=d.getFullYear()+'-'+brPad(d.getMonth()+1)+'-'+brPad(d.getDate())+' 星期'+'日一二三四五六'[d.getDay()];
  }
  function brStartClock(){ if(brTimer) return; brClock(); brTimer=setInterval(brClock,1000); }
  function brShow(){
    brResetEye('brLockEye', 'brLockPwd');
    document.documentElement.classList.add('br-locked');
    brStartClock();
    var p=document.getElementById('brLockPwd'); if(p) p.focus();
  }
  function brHide(){
    document.documentElement.classList.remove('br-locked');
    if(brTimer){ clearInterval(brTimer); brTimer=null; }
  }
  function brMsg(m){ var e=document.getElementById('brLockMsg'); if(e) e.textContent=m||''; }
  function brUnlock(){
    var pe=document.getElementById('brLockPwd'); var pwd=pe?pe.value:'';
    if(!pwd){ brMsg('请输入锁屏密码'); return; }
    if(!brHasCrypto()){ brMsg('当前环境不支持加密锁屏'); return; }
    var id=brBookId(); var rec=brGet(id);
    if(!rec){ brHide(); return; }
    // 密文可能存于 localStorage（小书）或 IndexedDB（大书，配额不足时）
    var dataPromise = rec.data ? Promise.resolve(rec.data) : brIDBGet(id);
    dataPromise.then(function(data){
      if(!data){ brMsg('锁屏数据丢失，请重新设置锁屏'); brHide(); return; }
      return brDecrypt(data, pwd).then(function(content){
        var ce=document.getElementById('content'); if(ce) ce.innerHTML=content;
        // 恢复锁屏前的滚动位置（重插 innerHTML 会重置到顶部）
        if (brSavedScroll) { requestAnimationFrame(function(){ window.scrollTo(0, brSavedScroll); }); }
        brHide(); brClear(id); if(pe) pe.value=''; brResetEye('brLockEye', 'brLockPwd'); brMsg('');
      });
    }).catch(function(e){
      var en = (e && e.name) || '';
      brMsg(en === 'OperationError' ? '密码错误，请重试' : ('解锁失败：' + ((e && e.message) || e || '未知错误')));
    });
  }
  function brLock(pwd){
    if(!brHasCrypto()){ alert('当前浏览器不支持加密锁屏（需通过 https 或本地文件打开）'); return Promise.reject('no-crypto'); }
    var ce=document.getElementById('content'); var content=ce?ce.innerHTML:'';
    brSavedScroll = window.scrollY;  // 锁屏前记录窗口滚动位置
    return brEncrypt(content, pwd).then(function(b64){
      return brSave(brBookId(), b64);
    }).then(function(){
      if(ce) ce.innerHTML=''; brShow();
    });
  }
  function brToggleEye(btnId, inputId){
    var btn=document.getElementById(btnId), inp=document.getElementById(inputId);
    if(!btn||!inp) return;
    var on=btn.classList.toggle('br-eye-on');
    inp.type = on ? 'text' : 'password';
    if(on) inp.focus();
  }
  function brResetEye(btnId, inputId){
    var btn=document.getElementById(btnId), inp=document.getElementById(inputId);
    if(btn) btn.classList.remove('br-eye-on');
    if(inp) inp.type='password';
  }
  function brOpenSet(){
    var m=document.getElementById('brSetPwdModal'); if(m) m.classList.add('show');
    var p=document.getElementById('brSetPwd1'); if(p) p.focus();
  }
  function brCloseSet(){
    var m=document.getElementById('brSetPwdModal'); if(m) m.classList.remove('show');
    var mm=document.getElementById('brSetPwdMsg'); if(mm) mm.textContent='';
    var p1=document.getElementById('brSetPwd1'); if(p1) p1.value='';
    brResetEye('brSetPwdEye', 'brSetPwd1');
  }
  function brConfirmSet(){
    var p1=document.getElementById('brSetPwd1'), mm=document.getElementById('brSetPwdMsg');
    var v1=p1?p1.value:'';
    if(!v1){ if(mm) mm.textContent='请输入锁屏密码'; return; }
    brLock(v1).then(function(){ brCloseSet(); }).catch(function(e){
      var msg = (e && e.message) ? e.message : String(e || '未知错误');
      if(mm) mm.textContent = '锁屏失败：' + msg;
      console.error('[brLock] 锁屏失败', e);
    });
  }
  function brTrigger(){
    if(document.documentElement.classList.contains('br-locked')) return;
    var rec=brGet(brBookId());
    if(rec && rec.locked){ brShow(); return; }
    brOpenSet();
  }
  // 统一锁屏入口：键盘快捷键与 App Shell 转发的按键共用。
  // 开屏密码门禁未通过时不锁屏，避免两个密码弹窗叠加。
  window.__brLockTrigger = function(){
    if(document.documentElement.classList.contains('br-locked')) return;
    if(document.documentElement.classList.contains('br-startup-locked')) return;
    brTrigger();
  };
  function brInit(){
    var ub=document.getElementById('brUnlockBtn'); if(ub) ub.addEventListener('click', brUnlock);
    var lp=document.getElementById('brLockPwd');
    if(lp) lp.addEventListener('keydown', function(e){ if(e.key==='Enter'){ e.preventDefault(); brUnlock(); } });
    var ok=document.getElementById('brSetPwdOk'); if(ok) ok.addEventListener('click', brConfirmSet);
    var sp=document.getElementById('brSetPwd1');
    if(sp) sp.addEventListener('keydown', function(e){ if(e.key==='Enter'){ e.preventDefault(); brConfirmSet(); } });
    var cx=document.getElementById('brSetPwdCancel'); if(cx) cx.addEventListener('click', brCloseSet);
    var fab=document.getElementById('brLockFab'); if(fab) fab.addEventListener('click', brTrigger);
    var eyeSet=document.getElementById('brSetPwdEye'); if(eyeSet) eyeSet.addEventListener('click', function(){ brToggleEye('brSetPwdEye','brSetPwd1'); });
    var eyeLock=document.getElementById('brLockEye'); if(eyeLock) eyeLock.addEventListener('click', function(){ brToggleEye('brLockEye','brLockPwd'); });
    var id=brBookId(); var rec=brGet(id);
    if(rec && rec.locked){ brSavedScroll = window.scrollY; brShow(); }
    else if(window.__BR_LOCK_ENABLED__ === true && !rec){ brOpenSet(); }
  }
  document.addEventListener('keydown', function(e){
    // ESC 关闭「设置锁屏密码」弹窗；不关闭已锁屏界面，避免绕过锁屏。
    if(e.key === 'Escape'){
      var sm = document.getElementById('brSetPwdModal');
      if(sm && sm.classList.contains('show')){
        e.preventDefault();
        e.stopImmediatePropagation();
        brCloseSet();
      }
      return;
    }
    // 仅按 L/Shift+L 锁屏；若同时按住 Cmd/Ctrl/Alt 则不锁屏，
    // 让浏览器默认的 Cmd+L(聚焦地址栏) 等快捷键正常工作，避免冲突。
    if(((e.key==='l')||(e.key==='L')) && !e.metaKey && !e.ctrlKey && !e.altKey){
      var ae=document.activeElement;
      var tag=ae&&ae.tagName?ae.tagName.toLowerCase():'';
      if(tag==='input'||tag==='textarea'||(ae&&ae.isContentEditable)) return;
      e.preventDefault();
      window.__brLockTrigger();
    }
  });
  // 开屏密码未验证通过时延后锁屏初始化，避免锁屏弹窗与开屏门禁叠加
  function brStartWhenReady(){
    if(document.documentElement.classList.contains('br-startup-locked')){
      window.addEventListener('br-startup-unlocked', function(){ brInit(); }, { once:true });
    } else {
      brInit();
    }
  }
  if(document.readyState==='loading'){ document.addEventListener('DOMContentLoaded', brStartWhenReady); }
  else { brStartWhenReady(); }
})();
"""

SYNC_CSS = r"""
/* 数据同步状态徽标 */
.br-sync-badge {
  position: fixed; top: 24px; right: 10px; z-index: 99998;
  padding: 4px 10px; border-radius: 12px; font-size: 12px; cursor: pointer;
  color: var(--reader-text); background: transparent;
  border: 1px solid rgba(128,128,128,0.4);
  box-shadow: 0 2px 6px rgba(0,0,0,0.15); user-select: none;
  transition: background 0.2s ease, color 0.2s ease;
}
.br-sync-badge.online { border-color: #1f9d55; color: #1f9d55; }
.br-sync-badge.online:hover { background: #1f9d55; color: #fff; }
.br-sync-badge.offline { border-color: #b45309; color: #b45309; }
.br-sync-badge.offline:hover { background: #b45309; color: #fff; }
.br-sync-detail { font-size: 11px; opacity: 0.85; margin-top: 2px; }

/* 数据同步面板（放大、内部独立滚动，可独立作为联网阅读器界面）
   背景/文字统一使用主题变量，并采用与顶部工具栏一致的毛玻璃效果 */
.br-sync-panel {
  position: fixed; top: 86px; right: 10px; bottom: 10px; width: 720px; max-width: 95vw; max-height: calc(100vh - 96px);
  z-index: 99998; background: rgba(128,128,128,0.22); backdrop-filter: blur(10px); -webkit-backdrop-filter: blur(10px);
  color: var(--reader-text); border: 1px solid rgba(128,128,128,0.3);
  border-radius: 12px; box-shadow: 0 12px 36px rgba(0,0,0,0.35); font-size: 13px;
  display: flex; flex-direction: column; overflow: hidden;
}
.br-sync-head { display: flex; justify-content: space-between; align-items: center; padding: 10px 14px; border-bottom: 1px solid rgba(128,128,128,0.3); font-weight: 600; }
.br-sync-x { background: none; border: none; color: var(--reader-text); opacity: 0.7; font-size: 18px; cursor: pointer; line-height: 1; }
.br-sync-x:hover { opacity: 1; }
.br-sync-status { padding: 6px 14px; font-size: 11px; opacity: 0.7; border-bottom: 1px solid rgba(128,128,128,0.3); }
.br-sync-key { display: flex; gap: 6px; padding: 8px 14px; border-bottom: 1px solid rgba(128,128,128,0.3); }
.br-sync-key input { flex: 1; padding: 6px 8px; border-radius: 6px; border: 1px solid rgba(128,128,128,0.3); background: rgba(128,128,128,0.08); color: var(--reader-text); }
.br-sync-key button { padding: 6px 10px; border-radius: 6px; border: none; background: rgba(128,128,128,0.2); color: var(--reader-text); cursor: pointer; }
.br-sync-key button:hover { background: rgba(128,128,128,0.32); }
.br-sync-tabs { display: flex; gap: 4px; padding: 8px 14px 0; }
.br-sync-tabs button { flex: 1; padding: 6px; background: rgba(128,128,128,0.08); color: var(--reader-text); opacity: 0.8; border: 1px solid rgba(128,128,128,0.3); border-radius: 6px; cursor: pointer; }
.br-sync-tabs button.active { background: #2563eb; color: #fff; border-color: #2563eb; opacity: 1; }
.br-sync-search { display: flex; gap: 6px; padding: 8px 14px; }
.br-sync-search input { flex: 1; padding: 6px 8px; border-radius: 6px; border: 1px solid rgba(128,128,128,0.3); background: rgba(128,128,128,0.08); color: var(--reader-text); }
.br-sync-search button, .br-sync-foot button { padding: 6px 10px; border-radius: 6px; border: none; background: #2563eb; color: #fff; cursor: pointer; }
.br-sync-toolbar { display: flex; flex-wrap: wrap; gap: 8px; padding: 6px 14px 10px; border-bottom: 1px solid rgba(128,128,128,0.3); }
.br-sync-toolbar .br-f { display: flex; flex-direction: column; gap: 2px; font-size: 10px; opacity: 0.7; }
.br-sync-toolbar .br-f select { appearance: none; -webkit-appearance: none; -moz-appearance: none; padding: 6px 26px 6px 8px; border-radius: 6px; border: 1px solid rgba(128,128,128,0.3); background: rgba(128,128,128,0.08) url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 24 24' fill='none' stroke='%23888888' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'><path d='M6 9l6 6 6-6'/></svg>") no-repeat right 8px center; color: var(--reader-text); font-size: 13px; min-width: 96px; cursor: pointer; outline: none; }
.br-sync-toolbar .br-f select:focus { border-color: #2563eb; }
.br-sync-list { padding: 4px 14px; overflow-y: auto; flex: 1 1 0; min-height: 0; }
.br-sync-item { display: flex; gap: 8px; align-items: flex-start; padding: 8px 10px; border-bottom: 1px solid rgba(128,128,128,0.18); cursor: pointer; }
.br-sync-item:hover { background: rgba(128,128,128,0.12); }
.br-sync-item .idx { flex: 0 0 28px; text-align: right; opacity: 0.55; font-size: 12px; font-variant-numeric: tabular-nums; padding-top: 1px; user-select: none; }
.br-sync-item .c { flex: 1; min-width: 0; }
.br-sync-item .t { font-weight: 600; cursor: pointer; }
.br-sync-item .t:hover { color: #60a5fa; text-decoration: underline; }
.br-sync-item .s { font-size: 11px; opacity: 0.7; word-break: break-all; margin-top: 2px; }
.br-sync-item .s.link { color: #4facfe; text-decoration: underline; }
.br-sync-item .meta { font-size: 10px; opacity: 0.55; margin-top: 2px; word-break: break-all; }
.br-sync-item .badge { display: inline-block; font-size: 10px; padding: 1px 6px; border-radius: 10px; margin-right: 4px; }
.br-sync-item .badge.ok { background: rgba(74,222,128,0.18); color: #4ade80; }
.br-sync-item .badge.fail { background: rgba(248,113,113,0.18); color: #f87171; }
.br-sync-pager { display: flex; justify-content: space-between; align-items: center; padding: 8px 14px; border-top: 1px solid rgba(128,128,128,0.3); }
.br-sync-pager button { padding: 4px 10px; background: rgba(128,128,128,0.08); color: var(--reader-text); border: 1px solid rgba(128,128,128,0.3); border-radius: 6px; cursor: pointer; }
.br-sync-foot { padding: 8px 14px; border-top: 1px solid rgba(128,128,128,0.3); }
"""

SYNC_HTML = r"""
<div id="brSyncBadge" class="br-sync-badge offline" title="点击显示/隐藏数据同步面板">接口: 离线(本地)</div>
<div id="brSyncPanel" class="br-sync-panel" style="display:none">
  <div class="br-sync-head"><span>数据同步</span><button id="brSyncClose" class="br-sync-x">×</button></div>
  <div class="br-sync-status" id="brSyncDetail">检测中…</div>
  <div class="br-sync-key">
    <input id="brSyncKey" placeholder="接口访问密钥（与服务端一致）" type="password" />
    <button id="brSyncSaveKey">保存密钥</button>
  </div>
  <div class="br-sync-tabs">
    <button data-col="books" class="active">书库</button>
    <button data-col="websites">书籍网站</button>
    <button data-col="crawls">爬取管理</button>
  </div>
  <div class="br-sync-search">
    <input id="brSyncSearch" placeholder="搜索…" />
    <button id="brSyncRefresh">刷新</button>
  </div>
  <div class="br-sync-toolbar" id="brSyncToolbar"></div>
  <div class="br-sync-list" id="brSyncList"></div>
  <div class="br-sync-pager">
    <button id="brSyncPrev">上一页</button>
    <span id="brSyncPageInfo"></span>
    <button id="brSyncNext">下一页</button>
  </div>
  <div class="br-sync-foot"><button id="brSyncPushBook">把本书加入书库</button></div>
</div>
"""

SYNC_JS = r"""
(function(){
  var API = window.__BR_API_BASE__ || '';
  // 后端地址统一动态读取：故障转移切换到其它实例端口时，只需更新 window.__BR_API_BASE__
  function apiBase(){ return window.__BR_API_BASE__ || ''; }
  var TIMEOUT = 8000;
  function el(id){ return document.getElementById(id); }
  function lsGet(k){ try { return JSON.parse(localStorage.getItem(k)||'null'); } catch(e){ return null; } }
  function lsSet(k,v){ try { localStorage.setItem(k, JSON.stringify(v)); } catch(e){} }
  function esc(s){ s = s==null?'':String(s); return s.replace(/[&<>"]/g, function(c){ return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]; }); }
  function getSecret(){
    try {
      var s = localStorage.getItem('br_api_secret');
      // 首次未手动设置过面板密钥时，自动复用阅读器主密钥（api_secret），
      // 使配置好密钥后数据同步面板开箱即用；不覆盖用户显式清空/自定义的值。
      if (s === null && window.READER_SECRET) {
        try { localStorage.setItem('br_api_secret', window.READER_SECRET); } catch(e){}
        return window.READER_SECRET;
      }
      return s || '';
    } catch(e){ return ''; }
  }
  function setSecret(v){ try { localStorage.setItem('br_api_secret', v || ''); } catch(e){} }
  function escAttr(s){ return esc(s==null?'':String(s)).replace(/'/g, '&#39;'); }

  var PAGE_SIZE = 30;
  var state = { col:'books', page:1, q:'', total:0, filters:{}, sort:'' };
  var optCache = { author:[], site:[] };

  function brApi(method, path, body){
    return new Promise(function(resolve, reject){
      if(!apiBase()){ reject(new Error('no-api')); return; }
      var xhr = new XMLHttpRequest();
      xhr.open(method, apiBase() + path, true);
      xhr.timeout = TIMEOUT;
      xhr.setRequestHeader('Content-Type','application/json');
      var sk = getSecret();
      if(sk){ xhr.setRequestHeader('X-API-Key', sk); }
      xhr.onload = function(){ var d=null; try{ d=JSON.parse(xhr.responseText); }catch(e){} resolve({status:xhr.status, data:d}); };
      xhr.onerror = function(){ reject(new Error('network')); };
      xhr.ontimeout = function(){ reject(new Error('timeout')); };
      xhr.send(body ? JSON.stringify(body) : null);
    });
  }

  function ik(v){ if(!v) return '?'; return v.available ? '✓'+(v.count!=null?('('+v.count+')'):'') : '✗'; }
  function setStatus(online, ifaces, msg){
    var b = el('brSyncBadge'); if(!b) return;
    b.className = 'br-sync-badge ' + (online?'online':'offline');
    b.textContent = online ? '接口: 在线' : (msg || '接口: 离线(本地)');
    var d = el('brSyncDetail');
    if(d){ d.textContent = (online && ifaces) ? ('书库 '+ik(ifaces.books)+' · 网站 '+ik(ifaces.websites)+' · 爬取 '+ik(ifaces.crawls)) : (msg || '未连接后端，使用本地缓存'); }
  }
  function detect(){
    if(!apiBase()){ setStatus(false, null, '未配置后端地址'); return; }
    brApi('GET','/api/health').then(function(r){
      if(r.status===200 && r.data && r.data.interfaces){ setStatus(true, r.data.interfaces); }
      else if(r.status===401){ setStatus(false, null, '密钥错误/未授权'); }
      else { setStatus(false); }
    }).catch(function(){ setStatus(false); });
  }

  function buildUrl(){
    var url = '/api/'+state.col+'?page='+state.page+'&page_size='+PAGE_SIZE+'&q='+encodeURIComponent(state.q||'');
    var f = state.filters;
    if(state.col==='books'){
      if(f.format) url += '&format='+encodeURIComponent(f.format);
      if(f.author) url += '&author='+encodeURIComponent(f.author);
    } else if(state.col==='crawls'){
      if(f.status) url += '&status='+encodeURIComponent(f.status);
      if(f.book_type) url += '&book_type='+encodeURIComponent(f.book_type);
      if(f.site_id) url += '&site_id='+encodeURIComponent(f.site_id);
    }
    if(state.sort){
      var sp = state.sort.split(' ');
      url += '&sort='+encodeURIComponent(sp[0])+'&order='+encodeURIComponent(sp[1]||'desc');
    }
    return url;
  }

  function pull(){
    var cacheKey = 'br_cache_'+state.col;
    var url = buildUrl();
    brApi('GET', url).then(function(r){
      if(r.status===200 && r.data && r.data.items){
        lsSet(cacheKey, {items:r.data.items, total:r.data.total, page:r.data.page, ts:Date.now(), source:'api'});
        render(r.data.items, r.data.total, 'api');
      } else if(r.status===401){ toast('密钥错误，访问被拒绝'); }
      else { throw new Error('bad'); }
    }).catch(function(){
      var c = lsGet(cacheKey);
      if(c && c.items){ render(c.items, c.total||c.items.length, 'cache'); }
      else { render([], 0, 'none'); }
    });
  }

  function fmtSize(n){ n=Number(n)||0; if(n>=1048576) return (n/1048576).toFixed(1)+' MB'; if(n>=1024) return Math.round(n/1024)+' KB'; return n+' B'; }
  function trunc(s, n){ s=String(s==null?'':s); return s.length>n? s.slice(0,n)+'…' : s; }

  function render(items, total, source){
    var box = el('brSyncList'); if(!box) return;
    state.total = total||0;
    var pinfo = el('brSyncPageInfo');
    if(pinfo){ pinfo.textContent = '第'+state.page+'页 / 共'+Math.max(1,Math.ceil(total/PAGE_SIZE))+'页 · '+total+' 条 ('+(source==='cache'?'本地缓存':source==='api'?'后端':'空')+')'; }
    if(!items || !items.length){ box.innerHTML = '<div class="br-sync-item"><div class="c"><div class="s">暂无数据</div></div></div>'; return; }
    var html = '';
    for(var i=0;i<items.length;i++){
      var it = items[i];
      var idx = (state.page-1)*PAGE_SIZE + i + 1;
      if(state.col==='books'){
        var btitle = it.title || it.name || ('#'+(it.book_key || it.id));
        var sub = [it.author, it.format].filter(Boolean).join(' · ');
        var cats = String(it.categories || '').split(',').map(function(x){{return x.trim();}}).filter(Boolean).join(' | ');
        var catMeta = cats ? '<span title="'+escAttr(cats)+'">分类:'+esc(trunc(cats,24))+'</span>' : '';
        var meta = [it.add_date, it.tags?('标签:'+it.tags):'', it.file_size?fmtSize(it.file_size):''].filter(Boolean).join(' · ');
        meta = [meta, catMeta].filter(Boolean).join(' · ');
        html += '<div class="br-sync-item" data-open="book" data-book-key="'+escAttr(it.book_key||'')+'">'
              + '<span class="idx">'+idx+'</span>'
              + '<div class="c">'
              + '<div class="t br-t" data-copy="'+escAttr(btitle)+'" title="点击复制书名">'+esc(btitle)+'</div>'
              + (sub?'<div class="s">'+esc(sub)+'</div>':'')
              + (meta?'<div class="meta">'+esc(meta)+'</div>':'')
              + '</div></div>';
      } else if(state.col==='websites'){
        var wname = it.name || it.title || it.url || ('#'+it.id);
        var wurl = it.url || '';
        html += '<div class="br-sync-item" data-open="link" data-url="'+escAttr(wurl)+'">'
              + '<span class="idx">'+idx+'</span>'
              + '<div class="c">'
              + '<div class="t br-t" data-copy="'+escAttr(wurl||wname)+'" title="点击复制链接">'+esc(wname)+'</div>'
              + '<div class="s link">'+(wurl?esc(wurl):'(无链接)')+'</div>'
              + '</div></div>';
      } else {
        var bid = it.novel_id || it.book_id || it.bookId || '';
        var ctime = it.crawl_time || it.created_at || '';
        var site = it.site_name || it.site_url || it.website || it.book_type || '—';
        var st = it.status || '';
        var stBadge = st==='success' ? '<span class="badge ok">成功</span>' : (st==='failed' ? '<span class="badge fail">失败</span>' : (st?('<span class="badge">'+esc(st)+'</span>'):''));
        var ctitle = it.novel_title || it.title || ('书籍 '+bid);
        var sub2 = [('书籍ID: '+bid), ('网站: '+site)].join(' · ');
        var metaParts = [];
        if(stBadge) metaParts.push(stBadge);
        metaParts.push('类型: '+esc(it.book_type||'—'));
        metaParts.push('章节: '+esc(it.chapter_count!=null?it.chapter_count:'-'));
        metaParts.push('时间: '+esc(ctime));
        html += '<div class="br-sync-item" data-open="book" data-book-key="'+escAttr(it.book_key||'')+'">'
              + '<span class="idx">'+idx+'</span>'
              + '<div class="c">'
              + '<div class="t br-t" data-copy="'+escAttr(ctitle)+'" title="点击复制书名">'+esc(ctitle)+'</div>'
              + '<div class="s">'+esc(sub2)+'</div>'
              + '<div class="meta">'+metaParts.join(' · ')+'</div>'
              + '</div></div>';
      }
    }
    box.innerHTML = html;
  }

  function pushBook(){
    if(!API){ alert('未配置后端接口，已仅保存在本地'); return; }
    // 优先使用真实硬盘路径（加入书库的 path 必须是实际文件地址，而非书名/书籍ID）
    var path = window.__BR_BOOK_FILE_PATH__ || window.__BR_BOOK_ID__ || '';
    if(!path){ alert('无法获取本书标识'); return; }
    var title = (document.title||'').replace(/\s*[-–|].*$/,'').trim() || path;
    var payload = { path:path, title:title, tags:'浏览器导入' };
    brApi('GET','/api/books/'+encodeURIComponent(path)).then(function(r){
      if(r.status===401){ throw new Error('auth'); }
      if(r.status===200 && r.data && r.data.item){ return {existed:true}; }
      return brApi('POST','/api/books', payload).then(function(rr){
        if(rr.status===401){ throw new Error('auth'); }
        return {existed: rr.data && rr.data.existed};
      });
    }).then(function(res){ toast(res.existed ? '本书已存在于书库（未重复入库）' : '已加入书库'); detect(); })
      .catch(function(){ toast('接口不可用或密钥错误，已保存到本地'); });
  }

  function brOpenBook(bookKey){
    if(!bookKey){ toast('该书籍暂无可用标识，无法打开'); return; }
    brApi('POST','/api/open_book', {book:bookKey}).then(function(r){
      if(r.status===200 && r.data && r.data.success){ toast('已请求在服务端打开本书'); }
      else if(r.status===401){ toast('密钥错误，访问被拒绝'); }
      else { var m = (r.data && (r.data.error || r.data.message)) || '未知错误'; toast('打开失败：' + m); }
    }).catch(function(){ toast('接口不可用或密钥错误'); });
  }

  function copyText(text){
    text = (text==null?'':String(text));
    if(navigator.clipboard && navigator.clipboard.writeText){
      navigator.clipboard.writeText(text).then(function(){ toast('已复制：'+trunc(text,18)); }, function(){ fallbackCopy(text); });
    } else { fallbackCopy(text); }
  }
  function fallbackCopy(text){
    try{
      var ta=document.createElement('textarea'); ta.value=text; ta.style.position='fixed'; ta.style.opacity='0';
      document.body.appendChild(ta); ta.focus(); ta.select(); document.execCommand('copy'); document.body.removeChild(ta);
      toast('已复制：'+trunc(text,18));
    }catch(e){ toast('复制失败'); }
  }
  function sel(id, label, opts, val){
    var h='<label class="br-f"><span>'+esc(label)+'</span><select id="'+id+'">';
    for(var i=0;i<opts.length;i++){
      var o=opts[i];
      h+='<option value="'+escAttr(o[0])+'"'+(String(o[0])===String(val||'')?' selected':'')+'>'+esc(o[1])+'</option>';
    }
    h+='</select></label>';
    return h;
  }
  function renderToolbar(){
    var tb=el('brSyncToolbar'); if(!tb) return;
    var col=state.col, html='';
    if(col==='books'){
      html+=sel('brFmt','格式',[['','全部'],['txt','txt'],['md','md'],['epub','epub'],['pdf','pdf'],['mobi','mobi'],['azw','azw'],['azw3','azw3']], state.filters.format);
      var aopts=[['','全部']]; for(var i=0;i<optCache.author.length;i++) aopts.push([optCache.author[i], optCache.author[i]]);
      html+=sel('brAuthor','作者', aopts, state.filters.author);
      html+=sel('brSort','排序',[['add_date desc','添加时间 ↓'],['title asc','书名 ↑'],['title desc','书名 ↓'],['author asc','作者 ↑'],['file_size desc','大小 ↓'],['file_size asc','大小 ↑']], state.sort);
    } else if(col==='crawls'){
      html+=sel('brStatus','状态',[['','全部'],['success','成功'],['failed','失败']], state.filters.status);
      html+=sel('brBt','类型',[['','全部'],['短篇','短篇'],['连载','连载']], state.filters.book_type);
      var sopts=[['','全部']]; for(var j=0;j<optCache.site.length;j++) sopts.push([optCache.site[j].id, optCache.site[j].name]);
      html+=sel('brSite','网站', sopts, state.filters.site_id);
      html+=sel('brSort','排序',[['crawl_time desc','爬取时间 ↓'],['crawl_time asc','爬取时间 ↑'],['novel_title asc','书名 ↑'],['novel_title desc','书名 ↓'],['chapter_count desc','章节数 ↓'],['status asc','状态 ↑']], state.sort);
    } else {
      html+=sel('brSort','排序',[['id desc','ID ↓'],['name asc','名称 ↑'],['rating desc','评分 ↓']], state.sort);
    }
    tb.innerHTML=html;
  }
  function loadFilterOptions(col){
    if(col==='books'){
      brApi('GET','/api/distinct?collection=books&field=author').then(function(r){
        if(r.status===200 && r.data && r.data.values){ optCache.author=r.data.values; renderToolbar(); }
      }).catch(function(){});
    } else if(col==='crawls'){
      brApi('GET','/api/websites?page=1&page_size=300').then(function(r){
        if(r.status===200 && r.data && r.data.items){ optCache.site=r.data.items.map(function(s){ return {id:String(s.id), name:s.name}; }); renderToolbar(); }
      }).catch(function(){});
    }
  }
  function activateTab(c){
    state.col=c; state.page=1; state.q=''; state.filters={}; state.sort='';
    var s2=el('brSyncSearch'); if(s2) s2.value='';
    var tabs=document.querySelectorAll('.br-sync-tabs button');
    for(var j=0;j<tabs.length;j++){ tabs[j].classList.toggle('active', tabs[j].getAttribute('data-col')===c); }
    renderToolbar();
    loadFilterOptions(c);
    pull();
  }

  var toastTimer=null;
  function toast(msg){
    var t = el('brSyncToast');
    if(!t){ t = document.createElement('div'); t.id='brSyncToast'; t.style.cssText='position:fixed;left:50%;top:20px;transform:translateX(-50%);background:#111827;color:#fff;padding:8px 14px;border-radius:8px;z-index:99999;font-size:13px;box-shadow:0 4px 12px rgba(0,0,0,.4)'; document.body.appendChild(t); }
    t.textContent = msg; t.style.display='block';
    clearTimeout(toastTimer); toastTimer=setTimeout(function(){ t.style.display='none'; }, 2200);
  }

  function openPanel(){ var p=el('brSyncPanel'); if(p) p.style.display='flex'; var k=el('brSyncKey'); if(k) k.value=getSecret(); activateTab(state.col); }
  function closePanel(){ var p=el('brSyncPanel'); if(p) p.style.display='none'; }

  function bind(){
    var b=el('brSyncBadge'); if(b) b.addEventListener('click', function(){ var p=el('brSyncPanel'); if(p && p.style.display!=='none'){ closePanel(); } else { openPanel(); } });
    var x=el('brSyncClose'); if(x) x.addEventListener('click', closePanel);
    var rf=el('brSyncRefresh'); if(rf) rf.addEventListener('click', function(){ pull(); });
    var s=el('brSyncSearch'); if(s) s.addEventListener('keydown', function(e){ if(e.key==='Enter'){ state.q=s.value; state.page=1; pull(); } });
    var prev=el('brSyncPrev'); if(prev) prev.addEventListener('click', function(){ if(state.page>1){ state.page--; pull(); } });
    var next=el('brSyncNext'); if(next) next.addEventListener('click', function(){ state.page++; pull(); });
    var pb=el('brSyncPushBook'); if(pb) pb.addEventListener('click', pushBook);
    var skb=el('brSyncSaveKey'); if(skb) skb.addEventListener('click', function(){ var k=el('brSyncKey'); if(k){ setSecret(k.value||''); toast('密钥已保存到本地'); detect(); } });
    var list=el('brSyncList');
    if(list){ list.addEventListener('click', function(e){
      var t = (e.target && e.target.closest) ? e.target.closest('.br-t') : null;
      if(t){ copyText(t.getAttribute('data-copy')||t.textContent); return; }
      var row = (e.target && e.target.closest) ? e.target.closest('.br-sync-item') : null;
      if(!row) return;
      var open = row.getAttribute('data-open');
      if(open==='link'){ var u=row.getAttribute('data-url'); if(u) window.open(u,'_blank'); }
      else if(open==='book'){ var k=row.getAttribute('data-book-key'); if(k) brOpenBook(k); }
    }); }
    var tb=el('brSyncToolbar');
    if(tb){ tb.addEventListener('change', function(e){
      var id=e.target.id, v=e.target.value;
      if(id==='brFmt') state.filters.format=v;
      else if(id==='brAuthor') state.filters.author=v;
      else if(id==='brStatus') state.filters.status=v;
      else if(id==='brBt') state.filters.book_type=v;
      else if(id==='brSite') state.filters.site_id=v;
      else if(id==='brSort') state.sort=v;
      state.page=1; pull();
    }); }
    var tabs=document.querySelectorAll('.br-sync-tabs button');
    for(var i=0;i<tabs.length;i++){ tabs[i].addEventListener('click', function(){ activateTab(this.getAttribute('data-col')); }); }
  }

  if(document.readyState==='loading'){ document.addEventListener('DOMContentLoaded', function(){ bind(); detect(); }); }
  else { bind(); detect(); }
  setInterval(function(){ detect(); }, 30000);

  window.brSync = {
    api: function(m,p,b){ return brApi(m,p,b); },
    openBook: function(k){ brOpenBook(k); },
    base: function(){ return apiBase(); },
    secret: getSecret
  };
})();
"""

def _get_reader_instance_id() -> str:
    """当前进程（=当前阅读器实例）的标识，注入页面用于校验服务归属。

    多实例并存时，页面必须只认自己这个实例启动的服务；
    延迟导入避免与 browser_reader_server_manager 形成循环导入。
    """
    try:
        from src.utils.browser_reader_server_manager import get_process_instance_id
        return get_process_instance_id()
    except Exception:
        return ""


class BrowserReader:
    """浏览器阅读器类"""

    @staticmethod
    def get_permission_script():
        """生成权限检查JavaScript代码"""
        try:
            from src.utils.multi_user_manager import MultiUserManager
            user_permissions = MultiUserManager.get_current_user_permissions()
            is_multi_user = MultiUserManager.is_multi_user_enabled()
            current_user = MultiUserManager.get_current_user()
            
            # 确保包含浏览器阅读器需要的细粒度权限
            required_permissions = [
                "book.read", "book.write", "book.add", "book.delete",
                "bookmark.read", "bookmark.write", "bookmark.delete",
                "settings.read", "settings.write",
                "search.read", "stats.read"
            ]
            
            # 添加缺失的权限
            for perm in required_permissions:
                if perm not in user_permissions:
                    user_permissions.append(perm)
                    
        except:
            user_permissions = [
                "read", "write", "delete", "manage_users", "manage_books", "manage_settings",
                "book.read", "book.write", "book.add", "book.delete",
                "bookmark.read", "bookmark.write", "bookmark.delete",
                "settings.read", "settings.write",
                "search.read", "stats.read"
            ]
            is_multi_user = False
            current_user = {"id": 1, "role": "super_admin"}
        
        permissions_json = json.dumps(user_permissions)
        user_json = json.dumps(current_user)
        
        return f"""
        // 权限管理
        window.userPermissions = {permissions_json};
        window.isMultiUser = {str(is_multi_user).lower()};
        window.currentUser = {user_json};
        
        function hasPermission(permission) {{
            return window.userPermissions.includes(permission);
        }}
        
        function checkPermission(operation) {{
            if (!hasPermission(operation)) {{
                alert(t('browser_reader.permission_denied', {{operation: operation}}));
                return false;
            }}
            return true;
        }}
        """

    @staticmethod
    def get_translations():
        """获取浏览器阅读器的翻译"""
        try:
            from src.locales.i18n_manager import get_global_i18n, init_global_i18n
            try:
                i18n = get_global_i18n()
            except RuntimeError:
                init_global_i18n()
                i18n = get_global_i18n()
            
            # 获取当前语言
            current_lang = getattr(i18n, 'current_language', 'zh_CN')
            
            # 直接从文件加载翻译数据
            import json
            import os
            translation_file = f'/Users/yanghao/data/app/python/newreader/src/locales/{current_lang}/translation.json'
            
            if os.path.exists(translation_file):
                with open(translation_file, 'r', encoding='utf-8') as f:
                    file_translations = json.load(f)
                    browser_translations = file_translations.get('browser_reader', {})
            else:
                # 如果文件不存在，使用默认翻译
                browser_translations = {
                    "title": "浏览器阅读器",
                    "permission_denied": "无权限执行此操作: {{operation}}",
                    "font_button": "字体",
                    "font_settings_title": "字体设置",
                    "highlight_button": "高亮",
                    "notes_button": "笔记",
                    "search_button": "搜索",
                    "stats_button": "统计",
                    "pagination_settings": "翻页设置",
                    "print_button": "打印",
                    "progress_sync": "进度同步",
                    "import_file": "导入文件",
                    "bottom": "底部",
                    "toc_toggle_title": "目录",
                    "bookmark_title": "书签",
                    "auto_scroll_start": "开始滚动",
                    "reset_button": "重置",
                    "preview": "预览",
                    "load": "加载",
                    "delete": "删除",
                    "no_custom_themes": "暂无自定义主题",
                    "theme_manager": "主题管理",
                    "note_placeholder": "输入笔记内容...",
                    "search_placeholder": "搜索内容...",
                    "auto_extract_title": "自动从文件名提取",
                    "add_directory": "添加目录",
                    "add_directory_title": "添加目录",
                    "select_directory_label": "选择目录",
                    "select_directory_hint": "将目录拖放到此处",
                    "or_click_select_directory": "或点击选择目录",
                    "selected_directory": "已选择的目录",
                    "no_directory_selected": "未选择目录",
                    "directory_path": "目录路径",
                    "directory_path_placeholder": "请输入书籍所在目录的路径",
                    "recursive_scan": "递归扫描子目录",
                    "confirm_add_directory": "确认添加",
                    "scan_in_progress": "正在扫描目录...",
                    "scan_success": "成功添加 {count} 本书籍",
                    "scan_failed": "扫描目录失败",
                    "no_books_found": "目录中没有找到支持的书籍文件",
                    "position_jump": {
                        "title": "位置跳转",
                        "input_label": "输入位置百分比 (0-100):",
                        "input_placeholder": "0.00",
                        "jump_button": "跳转",
                        "jump_button_title": "跳转到指定位置",
                        "quick_jump_label": "快速跳转:",
                        "jump_25": "25%",
                        "jump_50": "50%",
                        "jump_75": "75%",
                        "input_error": "请输入0-100之间的数值（支持小数点后两位）",
                        "jump_success": "已跳转到 {percentage}% 位置",
                        "jump_25_success": "已跳转到 25% 位置",
                        "jump_50_success": "跳转到 50% 位置",
                        "jump_75_success": "跳转到 75% 位置"
                    },
                    "paragraph_spacing_label": "段落间距：",
                    "paragraph_spacing_changed": "段落间距已调整为 {value}",
                    "view_file_button": "查看文件",
                    "view_file_title": "文件信息",
                    "view_file_name": "文件名",
                    "view_file_path": "路径",
                    "view_file_size": "大小",
                    "view_file_format": "格式",
                    "view_file_download": "下载文件",
                    "view_file_no_path": "无文件路径信息",
                    "view_file_unknown": "未知",
                    "view_file_cannot_open": "无法在浏览器中直接打开本地文件",
                    "vocab_button": "生词本",
                    "vocab_title": "生词本",
                    "vocab_empty": "请先选中文本",
                    "vocab_exists": "该生词已存在",
                    "vocab_added": "已加入生词本",
                    "vocab_empty_list": "生词本为空",
                    "vocab_add": "加入生词本",
                    "vocab_add_failed": "添加失败",
                    "shortcut_paragraph_spacing": "段落间距",
                    "shortcut_view_file": "查看文件",
                    "shortcut_vocab": "生词本",
                    "shortcut_toolbar": "工具栏",
                    "boss_key": "老板键"
                }
            
            # 返回带有 browser_reader / common 命名空间的翻译
            # （网页端 JS 的 t() 会引用 common.xxx，必须一并注入）
            return {'browser_reader': browser_translations,
                    'common': file_translations.get('common', {})}
        except:
            # 如果无法加载翻译，直接从文件加载
            import json
            import os
            
            try:
                translation_file = '/Users/yanghao/data/app/python/newreader/src/locales/zh_CN/translation.json'
                if os.path.exists(translation_file):
                    with open(translation_file, 'r', encoding='utf-8') as f:
                        file_translations = json.load(f)
                        browser_translations = file_translations.get('browser_reader', {})
                        return {'browser_reader': browser_translations,
                                'common': file_translations.get('common', {})}
            except:
                pass
            
            # 如果文件也加载失败，返回基本的键值对
            return {
                "common": {},
                "browser_reader": {
                    "title": "浏览器阅读器",
                    "permission_denied": "无权限执行此操作: {operation}",
                    "font_button": "字体",
                    "font_settings_title": "字体设置",
                    "highlight_button": "高亮",
                    "notes_button": "笔记",
                    "search_button": "搜索",
                    "stats_button": "统计",
                    "pagination_settings": "翻页设置",
                    "print_button": "打印",
                    "progress_sync": "进度同步",
                    "import_file": "导入文件",
                    "bottom": "底部",
                    "toc_toggle_title": "目录",
                    "bookmark_title": "书签",
                    "auto_scroll_start": "开始滚动",
                    "reset_button": "重置",
                    "preview": "预览",
                    "load": "加载",
                    "delete": "删除",
                    "no_custom_themes": "暂无自定义主题",
                    "theme_manager": "主题管理",
                    "add_directory": "添加目录",
                    "add_directory_title": "添加目录",
                    "select_directory_label": "选择目录",
                    "select_directory_hint": "将目录拖放到此处",
                    "or_click_select_directory": "或点击选择目录",
                    "selected_directory": "已选择的目录",
                    "no_directory_selected": "未选择目录",
                    "directory_path": "目录路径",
                    "directory_path_placeholder": "请输入书籍所在目录的路径",
                    "recursive_scan": "递归扫描子目录",
                    "confirm_add_directory": "确认添加",
                    "scan_in_progress": "正在扫描目录...",
                    "scan_success": "成功添加 {count} 本书籍",
                    "scan_failed": "扫描目录失败",
                    "no_books_found": "目录中没有找到支持的书籍文件",
                    "position_jump": {
                        "title": "位置跳转",
                        "input_label": "输入位置百分比 (0-100):",
                        "input_placeholder": "0.00",
                        "jump_button": "跳转",
                        "jump_button_title": "跳转到指定位置",
                        "quick_jump_label": "快速跳转:",
                        "jump_25": "25%",
                        "jump_50": "50%",
                        "jump_75": "75%",
                        "input_error": "请输入0-100之间的数值（支持小数点后两位）",
                        "jump_success": "已跳转到 {percentage}% 位置",
                        "jump_25_success": "已跳转到 25% 位置",
                        "jump_50_success": "已跳转到 50% 位置",
                        "jump_75_success": "跳转到 75% 位置"
                    },
                    "speech_settings": "朗读设置",
                    "shortcut_toolbar": "工具栏",
                    "boss_key": "老板键"
                }
            }

    # 可用字体列表
    FONT_FAMILIES = {
        "system": {
            "name": "系统默认",
            "value": "-apple-system, BlinkMacSystemFont, 'Segoe UI', 'Microsoft YaHei', sans-serif"
        },
        "serif": {
            "name": "宋体/衬线",
            "value": "'SimSun', 'Songti SC', 'Times New Roman', serif"
        },
        "sans-serif": {
            "name": "黑体/无衬线",
            "value": "'SimHei', 'Microsoft YaHei', 'Arial', sans-serif"
        },
        "georgia": {
            "name": "Georgia",
            "value": "'Georgia', 'Times New Roman', serif"
        },
        "kai": {
            "name": "楷体",
            "value": "'KaiTi', 'STKaiti', '楷体', serif"
        },
        "fangsong": {
            "name": "仿宋",
            "value": "'FangSong', 'STFangsong', '仿宋', serif"
        },
        "monospace": {
            "name": "等宽字体",
            "value": "'Courier New', 'Consolas', monospace"
        }
    }

    # 默认阅读主题
    THEMES = {
        "light": {
            "name": "浅色主题",
            "background": "#ffffff",
            "text": "#333333",
            "title": "#000000",
            "line_height": "1.8",
            "font_size": "18",
            "font_family": '"Georgia", "Microsoft YaHei", serif',
            "font_weight": "normal",
            "font_style": "normal",
            "text_decoration": "none",
            "letter_spacing": "0",
            "word_spacing": "0",
            "text_align": "justify",
            "width": "800px",
            "padding": "40px"
        },
        "dark": {
            "name": "深色主题",
            "background": "#1a1a1a",
            "text": "#e0e0e0",
            "title": "#ffffff",
            "line_height": "1.8",
            "font_size": "18",
            "font_family": '"Georgia", "Microsoft YaHei", serif',
            "font_weight": "normal",
            "font_style": "normal",
            "text_decoration": "none",
            "letter_spacing": "0",
            "word_spacing": "0",
            "text_align": "justify",
            "width": "800px",
            "padding": "40px"
        },
        "sepia": {
            "name": "羊皮纸主题",
            "background": "#f4ecd8",
            "text": "#5b4636",
            "title": "#3b3129",
            "line_height": "1.8",
            "font_size": "18",
            "font_family": '"Georgia", "Microsoft YaHei", serif',
            "font_weight": "normal",
            "font_style": "normal",
            "text_decoration": "none",
            "letter_spacing": "0",
            "word_spacing": "0",
            "text_align": "justify",
            "width": "800px",
            "padding": "40px"
        },
        "matrix": {
            "name": "黑客绿主题",
            "background": "#000000",
            "text": "#00ff00",
            "title": "#00ff00",
            "line_height": "1.8",
            "font_size": "18",
            "font_family": '"Courier New", monospace',
            "font_weight": "normal",
            "font_style": "normal",
            "text_decoration": "none",
            "letter_spacing": "0",
            "word_spacing": "0",
            "text_align": "left",
            "width": "800px",
            "padding": "40px"
        },
        "ocean": {
            "name": "海洋蓝主题",
            "background": "#0a1628",
            "text": "#7dd3fc",
            "title": "#38bdf8",
            "line_height": "1.8",
            "font_size": "18",
            "font_family": '"Georgia", "Microsoft YaHei", serif',
            "font_weight": "normal",
            "font_style": "normal",
            "text_decoration": "none",
            "letter_spacing": "0",
            "word_spacing": "0",
            "text_align": "justify",
            "width": "800px",
            "padding": "40px"
        },
        "forest": {
            "name": "森林绿主题",
            "background": "#0d1f0d",
            "text": "#90EE90",
            "title": "#98FB98",
            "line_height": "1.8",
            "font_size": "18",
            "font_family": '"Georgia", "Microsoft YaHei", serif',
            "font_weight": "normal",
            "font_style": "normal",
            "text_decoration": "none",
            "letter_spacing": "0",
            "word_spacing": "0",
            "text_align": "justify",
            "width": "800px",
            "padding": "40px"
        },
        "warm": {
            "name": "暖色调主题",
            "background": "#fef3c7",
            "text": "#78350f",
            "title": "#451a03",
            "line_height": "1.8",
            "font_size": "18",
            "font_family": '"Georgia", "Microsoft YaHei", serif',
            "font_weight": "normal",
            "font_style": "normal",
            "text_decoration": "none",
            "letter_spacing": "0",
            "word_spacing": "0",
            "text_align": "justify",
            "width": "800px",
            "padding": "40px"
        },
        "purple": {
            "name": "紫罗兰主题",
            "background": "#2d1b4e",
            "text": "#e9d5ff",
            "title": "#d8b4fe",
            "line_height": "1.8",
            "font_size": "18",
            "font_family": '"Georgia", "Microsoft YaHei", serif',
            "font_weight": "normal",
            "font_style": "normal",
            "text_decoration": "none",
            "letter_spacing": "0",
            "word_spacing": "0",
            "text_align": "justify",
            "width": "800px",
            "padding": "40px"
        }
    }

    # 合并终端阅读器主题，使浏览器阅读器与终端样式保持同步，并增加可选主题数量
    _merge_terminal_reader_themes_into(THEMES)

    # 确保所有主题都包含段落间距默认值（避免段落默认紧贴，单位 px）
    for _theme in THEMES.values():
        _theme.setdefault('paragraph_spacing', '12')

    @staticmethod
    def create_reader_html(content: str, title: str = "书籍阅读", theme: str = "light", 
                        custom_settings: Optional[Dict[str, str]] = None,
                        save_progress_url: Optional[str] = None,
                        load_progress_url: Optional[str] = None,
                        book_id: Optional[str] = None,
                        initial_progress: Optional[float] = None,
                        browser_server_host: str = "localhost",
                        browser_server_port: int = 54321,
                        browser_server_base_port: Optional[int] = None,
                        file_path: Optional[str] = None,
                        lock_enabled: bool = False,
                        api_base_url: Optional[str] = None,
                        api_secret: Optional[str] = None,
                        progress_sync_enabled: Optional[bool] = None,
                        startup_password_enabled: bool = False,
                        startup_password: str = "",
                        download_txt_enabled: bool = False,
                        book_key: Optional[str] = None,
                        offline_library_url: Optional[str] = None,
                        initial_progress_ts: Optional[float] = None) -> str:
        """
        创建浏览器阅读器HTML
        
        Args:
            content: 书籍内容
            title: 书籍标题
            theme: 主题名称（light/dark/sepia）
            custom_settings: 自定义设置，可覆盖主题设置
            save_progress_url: 保存进度的API端点
            load_progress_url: 加载进度的API端点
            
        Returns:
            HTML字符串
        """
        # 开屏密码门禁资源：离线 file:// 阅读页与局域网 /reader 阅读页共用
        try:
            from src.utils import reader_web as _sg_mod
            _sg_css = _sg_mod.STARTUP_GATE_CSS
            _sg_html = _sg_mod.STARTUP_GATE_HTML
            _sg_js = _sg_mod.STARTUP_GATE_JS
            _startup_early_js = _sg_mod.render_startup_gate_early_js(
                bool(startup_password_enabled),
                _sg_mod.startup_password_hash(startup_password))
        except Exception as _sg_e:
            logger.warning(f"载入开屏密码门禁资源失败: {_sg_e}")
            _sg_css = _sg_html = _sg_js = _startup_early_js = ""

        # 故障转移扫描起始端口：未指定时取本实例实际端口
        if browser_server_base_port is None:
            browser_server_base_port = browser_server_port

        # 故障转移扫描参数：与后端端口选择使用同一套设置中心配置（browser_server.*）
        try:
            from src.config.config_manager import ConfigManager
            _bs_cfg = ConfigManager.get_instance().get_config().get("browser_server", {})
            _port_range_min = int(_bs_cfg.get("port_range_min", 10000) or 10000)
            _port_range_max = int(_bs_cfg.get("port_range_max", 60000) or 60000)
            _max_retry = int(_bs_cfg.get("max_retry_attempts", 10) or 10)
        except Exception:
            _port_range_min, _port_range_max, _max_retry = 10000, 60000, 10
        if _port_range_min > _port_range_max:
            _port_range_min, _port_range_max = _port_range_max, _port_range_min

        # 页面加载完成后执行的全局初始化
        global_init_code = """
        // 页面加载完成后执行
        document.addEventListener('DOMContentLoaded', function() {
            // 初始化主题（applyTheme 未定义，改用 applySettings 统一应用当前设置）
            applySettings(currentSettings);
            
            // 更新跳转弹窗的语言文本
            updatePositionJumpTranslations();
            
            // 加载保存的进度
            loadBookProgress();
            
            // 检查后端状态
            checkBackendStatus();
            
            // 启动自动保存进度（函数可能未实现，避免 ReferenceError 中断后续初始化）
            if (typeof startAutoSaveProgress === 'function') startAutoSaveProgress();
            
            // 初始化工具栏位置
            updateToolbarTogglePosition();
            
            // 添加键盘快捷键监听（主处理器已在下方统一注册并做了输入框防护；
            // 此处仅做安全兜底，避免引用未定义函数导致后续初始化中断）
            if (typeof handleKeyboardShortcuts === 'function') document.addEventListener('keydown', handleKeyboardShortcuts);
            
            // 初始化老板键模式
            initBossMode();
            
            // 初始化缩略图导航
            initMinimap();
            
            // 监听窗口大小变化
            if (typeof handleWindowResize === 'function') window.addEventListener('resize', handleWindowResize);
            
            // 监听滚动事件
            if (typeof handleScroll === 'function') window.addEventListener('scroll', handleScroll);
            
            // 初始化阅读统计
            if (typeof initReadingStats === 'function') initReadingStats();
            
            // 延迟初始化拖放区域（即使面板未打开也预先初始化）
            setTimeout(() => {
                const dropZone = document.getElementById('dropZone');
                if (dropZone) {
                    console.log('找到拖放区域，开始初始化');
                    console.log('拖放区域类名:', dropZone.className);
                    console.log('拖放区域样式:', window.getComputedStyle(dropZone));
                    initDropZone();
                } else {
                    console.log('未找到拖放区域');
                }
                
                // 初始化书籍状态检查
                initBookStatusCheck();
            }, 500);
        });
        """
        """
        创建浏览器阅读器HTML
        
        Args:
            content: 书籍内容
            title: 书籍标题
            theme: 主题名称（light/dark/sepia）
            custom_settings: 自定义设置，可覆盖主题设置
            save_progress_url: 保存进度的API端点
            load_progress_url: 加载进度的API端点
            
        Returns:
            HTML字符串
        """
        # 局域网版默认开启进度同步（与离线版对齐）；未显式指定时回退到原默认（禁用，需手动开启）
        _progress_sync_default = 'true' if progress_sync_enabled else 'false'

        # 获取主题设置
        settings = BrowserReader.THEMES.get(theme, BrowserReader.THEMES["light"]).copy()
        
        # 应用自定义设置
        if custom_settings:
            settings.update(custom_settings)
        
        # 段落间距默认值（避免段落默认紧贴，单位 px）
        settings.setdefault('paragraph_spacing', '12')

        # 生成主题下拉选项（内置主题 + 与终端同步的主题）
        theme_options_html = ""
        theme_custom_selected = ' selected="selected"' if theme == "custom" else ""
        _selected_theme_key = theme if theme in BrowserReader.THEMES else "light"
        for _key, _t in BrowserReader.THEMES.items():
            _label = str(_t.get("name", _key))
            # 转义 HTML 特殊字符，避免破坏 <option>
            _label = _label.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            _sel = ' selected="selected"' if _key == _selected_theme_key else ""
            theme_options_html += f'<option value="{_key}"{_sel}>{_label}</option>\n'

        # 获取翻译文本
        browser_reader_translations = BrowserReader.get_translations()
        browser_reader_title = browser_reader_translations.get('browser_reader', {}).get('title', '浏览器阅读器')

        # 将文件路径安全地序列化为 JS 字符串（用于「查看文件」功能）
        import json as _json
        file_path_js = _json.dumps(file_path or "")
        try:
            from src.core.book_categories import load_category_rules
            category_rules_js = _json.dumps(load_category_rules(), ensure_ascii=False)
        except Exception:
            category_rules_js = "{}"

        # 局域网阅读页专用：工具栏/文件信息弹窗的「下载 TXT」入口。
        # 文案占位符由下方的 t(...) 正则统一替换，保持多语言一致。
        download_toolbar_html = (
            '<button type="button" id="downloadBookBtn" onclick="downloadBookAsTxt()" '
            'title="{t(\'browser_reader.download_txt\')}">{t(\'browser_reader.download_txt\')}</button>'
        ) if download_txt_enabled else ""
        download_txt_js = "true" if download_txt_enabled else "false"

        # 生成HTML
        html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <script>
    // 语言包支持 - 必须在所有 body 内容之前定义，否则内联 document.write(t('...'))
    // 在解析期执行时会因 const TDZ / 函数未声明而报错，导致按钮与帮助文字空白。
    const translations = {str(BrowserReader.get_translations())};
    function t(key, params = {{}}) {{
        let value = key.split('.').reduce((obj, k) => obj && obj[k], translations);
        if (!value) return key;
        for (const [param, val] of Object.entries(params)) {{
            value = value.replace(new RegExp(`{{${{param}}}}`, 'g'), val);
        }}
        return value;
    }}
    // 本地导入书籍的分类规则（与 Python 端规则一致），仅用于浏览器离线导入
    const CATEGORY_RULES = {category_rules_js};
    function normalizeCategoryText(text) {{
        return String(text || '').normalize('NFKC').toLowerCase();
    }}
    function matchesCategoryAlias(source, alias) {{
        const value = normalizeCategoryText(alias);
        if (!value) return false;
        if (/^[a-z0-9]{{1,5}}$/.test(value)) {{
            return new RegExp('(^|[^a-z0-9])' + escapeRegExp(value) + '($|[^a-z0-9])').test(source);
        }}
        return source.indexOf(value) >= 0;
    }}
    function classifyCategoriesLocally(title, tags, content) {{
        const source = normalizeCategoryText(
            [title || '', tags || '', String(content || '').slice(0, 4000)].join(' ')
        );
        const result = [];
        for (const [name, aliases] of Object.entries(CATEGORY_RULES)) {{
            if (aliases.some(alias => matchesCategoryAlias(source, alias))) {{
                result.push(name);
            }}
        }}
        return result.join(',');
    }}
    </script>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title id="pageTitle" data-original-title="{title} - {browser_reader_title}">{title} - {browser_reader_title}</title>
    
    
    
    <style>
        /* 基础样式重置 */
        * {{
            margin: 0;
            padding: 0;
            box-sizing: border-box;
        }}

        /* 用 CSS 变量统一驱动颜色，便于运行时随主题/字体色联动更新 */
        :root {{
            --reader-text: {settings['text']};
            --reader-title: {settings['title']};
            --reader-bg: {settings['background']};
        }}

        /* 满屏阅读：书籍内容占满网页宽度，仅保留几像素左右边距 */
        body.full-width-reading {{
            max-width: 100%;
            padding-left: 8px;
            padding-right: 8px;
        }}
        body.full-width-reading .page-content {{
            padding-left: 8px;
            padding-right: 8px;
        }}

        body {{
            background-color: {settings['background']};
            color: var(--reader-text);
            font-family: {settings['font_family']};
            font-size: {settings['font_size']}px;
            line-height: {settings['line_height']};
            font-weight: {settings['font_weight']};
            font-style: {settings['font_style']};
            text-decoration: {settings['text_decoration']};
            letter-spacing: {settings['letter_spacing']}px;
            word-spacing: {settings['word_spacing']}px;
            text-align: {settings['text_align']};
            padding: {settings['padding']};
            margin: 0 auto;
            max-width: {settings['width']};
            min-height: 100vh;
            transition: all 0.3s ease;
        }}
        
        /* 标题样式 */
        h1 {{
            color: var(--reader-title);
            font-size: 2em;
            margin: 1em 0 0.5em 0;
            font-weight: bold;
        }}
        
        h2 {{
            color: var(--reader-title);
            font-size: 1.5em;
            margin: 0.8em 0 0.4em 0;
            font-weight: bold;
        }}
        
        h3 {{
            color: var(--reader-title);
            font-size: 1.2em;
            margin: 0.6em 0 0.3em 0;
            font-weight: bold;
        }}
        
        /* 段落样式 */
        p {{
            margin: 0.8em 0;
            text-align: justify;
            text-indent: 2em;
        }}
        
        /* 进度条样式 */
        .progress-bar {{
            position: fixed;
            bottom: 0;
            left: 0;
            width: 100%;
            height: 4px;
            background: rgba(128, 128, 128, 0.2);
            z-index: 1001;
        }}
        
        .progress-fill {{
            height: 100%;
            background: rgba(100, 149, 237, 0.6);
            width: 0%;
            transition: width 0.3s ease;
        }}
        
        .progress-info {{
            position: fixed;
            bottom: 10px;
            right: 10px;
            background: transparent;
            padding: 5px 10px;
            border-radius: 4px;
            font-size: 12px;
            box-shadow: 0 2px 5px rgba(0, 0, 0, 0.1);
            z-index: 1000;
            min-width: 100px;
            border: 1px solid rgba(128, 128, 128, 0.3);
            transition: background 0.3s ease;
        }}

        .progress-info:hover {{
            background: rgba(255, 255, 255, 0.95);
        }}

        /* 后端端口指示（右侧"进度"与"阅读统计"之间常驻，样式与"接口"徽标一致，随故障转移实时更新） */
        .backend-port-badge {{
            position: fixed;
            bottom: 50px;
            right: 10px;
            padding: 4px 10px;
            border-radius: 12px;
            font-size: 12px;
            color: var(--reader-text);
            background: transparent;
            border: 1px solid rgba(128,128,128,0.4);
            box-shadow: 0 2px 6px rgba(0,0,0,0.15);
            user-select: none;
            z-index: 1000;
            cursor: default;
            transition: background 0.2s ease, color 0.2s ease;
        }}

        .backend-port-badge.online {{
            border-color: #1f9d55;
            color: #1f9d55;
        }}

        .backend-port-badge.online:hover {{
            background: #1f9d55;
            color: #fff;
        }}

        .backend-port-badge.offline {{
            border-color: #b45309;
            color: #b45309;
        }}

        .backend-port-badge.offline:hover {{
            background: #b45309;
            color: #fff;
        }}

        /* 快捷键提示 */
        .keyboard-hint, #keyboardHint {{
            position: fixed !important;
            bottom: 45px !important;
            right: 10px !important;
            top: auto !important;
            left: auto !important;
            background: transparent;
            padding: 10px;
            border-radius: 4px;
            font-size: 11px;
            box-shadow: 0 2px 5px rgba(0, 0, 0, 0.1);
            z-index: 9999 !important;
            max-width: 200px;
            border: 1px solid rgba(128, 128, 128, 0.3);
            transition: background 0.3s ease;
        }}

        .keyboard-hint:hover, #keyboardHint:hover {{
            background: rgba(255, 255, 255, 0.95);
        }}

        .keyboard-hint h4, #keyboardHint h4 {{
            margin: 0 0 5px 0;
            font-size: 12px;
            color: var(--reader-title);
        }}

        .keyboard-hint ul {{
            margin: 0;
            padding-left: 15px;
        }}

        .keyboard-hint li {{
            margin: 2px 0;
        }}

        .keyboard-hint kbd {{
            background: rgba(128, 128, 128, 0.1);
            padding: 1px 4px;
            border-radius: 3px;
            font-family: monospace;
            transition: all 0.2s ease;
            border: 1px solid rgba(128, 128, 128, 0.2);
        }}

        .keyboard-hint kbd:hover {{
            background: rgba(255, 255, 255, 0.9);
            color: #000;
            border-color: rgba(0, 0, 0, 0.3);
        }}

        /* 章节目录 */
        .toc-container {{
            position: fixed;
            right: 20px;
            top: 80px;
            width: 250px;
            max-height: 70vh;
            background: transparent;
            border: 1px solid rgba(128, 128, 128, 0.3);
            border-radius: 8px;
            box-shadow: 0 4px 12px rgba(0, 0, 0, 0.15);
            z-index: 998;
            overflow-y: auto;
            display: none;
            transition: all 0.3s ease;
        }}

        .toc-container:hover {{
            background: rgba(255, 255, 255, 0.95);
        }}

        .toc-container.show {{
            display: block;
        }}
        
        .show {{
            display: block;
        }}

        .hide {{
            display: none;
        }}

        .toc-header {{
            padding: 12px 16px;
            border-bottom: 1px solid rgba(128, 128, 128, 0.3);
            display: flex;
            justify-content: space-between;
            align-items: center;
            position: sticky;
            top: 0;
            background: {settings['background']};
            z-index: 1;
        }}

        .toc-header h3 {{
            margin: 0;
            font-size: 16px;
            color: var(--reader-title);
        }}

        .toc-close {{
            background: none;
            border: none;
            font-size: 20px;
            cursor: pointer;
            color: var(--reader-text);
            padding: 0;
            width: 24px;
            height: 24px;
            display: flex;
            align-items: center;
            justify-content: center;
            border-radius: 4px;
        }}

        .toc-close:hover {{
            background: rgba(255, 255, 255, 0.9);
            color: #000;
            border-radius: 4px;
        }}

        .toc-list {{
            list-style: none;
            padding: 0;
            margin: 0;
        }}

        .toc-item {{
            padding: 8px 16px;
            cursor: pointer;
            transition: background 0.2s;
            font-size: 14px;
            border-bottom: 1px solid rgba(128, 128, 128, 0.1);
        }}

        .toc-item:hover {{
            background: rgba(128, 128, 128, 0.1);
        }}

        .toc-item.h1 {{
            font-weight: bold;
            padding-left: 16px;
        }}

        .toc-item.h2 {{
            padding-left: 32px;
        }}

        .toc-item.h3 {{
            padding-left: 48px;
        }}

        .toc-item.active {{
            background: rgba(100, 149, 237, 0.15);
            border-left: 3px solid rgba(100, 149, 237, 0.6);
        }}

        /* 目录切换按钮 */
        .toc-toggle-btn {{
            position: fixed;
            right: 20px;
            top: 70px;
            background: transparent;
            border: 1px solid rgba(128, 128, 128, 0.3);
            color: var(--reader-text);
            width: 40px;
            height: 40px;
            border-radius: 50%;
            cursor: pointer;
            font-size: 18px;
            display: flex;
            align-items: center;
            justify-content: center;
            box-shadow: 0 2px 5px rgba(0, 0, 0, 0.1);
            z-index: 997;
            transition: all 0.2s;
        }}

        .toc-toggle-btn:hover {{
            background: rgba(255, 255, 255, 0.9);
            color: #000;
            transform: scale(1.05);
        }}

        /* 搜索框 */
        .search-container {{
            position: fixed;
            top: 70px;
            left: 20px;
            background: transparent;
            padding: 10px;
            border-radius: 8px;
            box-shadow: 0 4px 12px rgba(0, 0, 0, 0.15);
            z-index: 997;
            display: none;
            border: 1px solid rgba(128, 128, 128, 0.3);
            transition: background 0.3s ease;
        }}

        .search-container:hover {{
            background: rgba(255, 255, 255, 0.95);
        }}

        .search-container.show {{
            display: block;
        }}

        .search-container input {{
            width: 200px;
            padding: 6px 10px;
            border: 1px solid rgba(128, 128, 128, 0.3);
            border-radius: 4px;
            background: rgba(128, 128, 128, 0.05);
            color: var(--reader-text);
            font-size: 14px;
            margin-right: 5px;
        }}

        .library-search input {{
            width: 200px;
            padding: 6px 10px;
            border: 1px solid rgba(128, 128, 128, 0.3);
            border-radius: 4px;
            background: rgba(128, 128, 128, 0.05);
            color: var(--reader-text);
            font-size: 14px;
            margin-right: 5px;
        }}

        .search-container button {{
            padding: 6px 12px;
            background: transparent;
            border: 1px solid rgba(128, 128, 128, 0.3);
            color: var(--reader-text);
            border-radius: 4px;
            cursor: pointer;
            font-size: 14px;
        }}

        .search-container button:hover {{
            color: #000;
            background: rgba(100, 149, 237, 0.8);
        }}

        .search-count {{
            font-size: 12px;
            margin-left: 10px;
            color: var(--reader-text);
        }}

        /* 书签按钮 */
        .bookmark-btn {{
            position: fixed;
            right: 70px;
            top: 70px;
            background: transparent;
            border: 1px solid rgba(128, 128, 128, 0.3);
            color: var(--reader-text);
            width: 40px;
            height: 40px;
            border-radius: 50%;
            cursor: pointer;
            font-size: 18px;
            display: flex;
            align-items: center;
            justify-content: center;
            box-shadow: 0 2px 5px rgba(0, 0, 0, 0.1);
            z-index: 997;
            transition: all 0.2s;
        }}

        .bookmark-btn:hover {{
            background: rgba(255, 255, 255, 0.9);
            color: #000;
            transform: scale(1.05);
        }}

        .bookmark-btn.bookmarked {{
            color: #ffd700;
            border-color: #ffd700;
        }}

        /* 阅读统计 */
        .reading-stats {{
            position: fixed;
            bottom: 140px;
            right: 10px;
            background: transparent;
            padding: 10px;
            border-radius: 4px;
            font-size: 11px;
            box-shadow: 0 2px 5px rgba(0, 0, 0, 0.1);
            z-index: 997;
            border: 1px solid rgba(128, 128, 128, 0.3);
            min-width: 120px;
            transition: background 0.3s ease;
            cursor: pointer;
            user-select: none;
        }}

        .reading-stats:hover {{
            background: rgba(255, 255, 255, 0.95);
        }}

        .reading-stats p {{
            margin: 3px 0;
        }}

        /* 高亮搜索结果 */
        ::-webkit-input-placeholder {{
            color: rgba(128, 128, 128, 0.5);
        }}
        
        /* 工具栏样式 */
        .toolbar {{
            position: fixed;
            top: 0;
            left: 0;
            right: 0;
            background: rgba(128, 128, 128, 0.22);
            backdrop-filter: blur(10px);
            -webkit-backdrop-filter: blur(10px);
            border-bottom: 1px solid rgba(128, 128, 128, 0.3);
            padding: 10px 20px;
            display: flex;
            justify-content: center;
            align-items: center;
            gap: 20px;
            z-index: 1000;
            box-shadow: 0 2px 10px rgba(0, 0, 0, 0.1);
            flex-wrap: wrap;
            transition: transform 0.3s ease, opacity 0.3s ease;
        }}

        /* 缩略图导航样式 */
        .minimap-container {{
            position: fixed;
            left: 0;
            top: 210px;
            width: 120px;
            height: 60vh;
            max-height: 600px;
            background: rgba(255, 255, 255, 0.05);
            border: 1px solid rgba(128, 128, 128, 0.3);
            border-left: none;
            border-radius: 0 8px 8px 0;
            z-index: 996;
            overflow: hidden;
            transition: all 0.3s ease;
            cursor: pointer;
            box-shadow: 2px 0 8px rgba(0, 0, 0, 0.1);
        }}

        .minimap-container:hover {{
            background: rgba(255, 255, 255, 0.1);
            width: 140px;
        }}

        .minimap-content {{
            position: absolute;
            left: 0;
            top: 0;
            right: 0;
            bottom: 0;
            overflow: hidden;
            background: rgba(0, 0, 0, 0.15);
            border-radius: 0 0 6px 0;
        }}
        
        .minimap-content-inner {{
            position: relative;
            width: 100%;
            height: 100%;
            transform-origin: top left;
            transform: scale(0.15);
            margin-left: 8px;
            margin-top: 8px;
            pointer-events: none;
            overflow: hidden;
        }}
        
        .minimap-content::-webkit-scrollbar {{
            width: 2px;
        }}
        
        .minimap-content::-webkit-scrollbar-track {{
            background: transparent;
        }}
        
        .minimap-content::-webkit-scrollbar-thumb {{
            background: rgba(128, 128, 128, 0.3);
            border-radius: 1px;
        }}

        .minimap-viewport {{
            position: absolute;
            left: -2px;
            right: -2px;
            width: calc(100% + 4px);
            background: rgba(100, 149, 237, 0.3);
            border: 3px solid rgba(100, 149, 237, 1);
            pointer-events: none;
            transition: top 0.05s ease, height 0.05s ease;
            box-shadow: 0 0 8px rgba(100, 149, 237, 0.8);
            min-height: 15px;
            border-radius: 2px;
        }}
        
        .minimap-viewport::before {{
            content: '';
            position: absolute;
            top: -2px;
            left: -2px;
            right: -2px;
            bottom: -2px;
            border: 1px solid rgba(255, 255, 255, 0.5);
            pointer-events: none;
            border-radius: 3px;
        }}
        
        .minimap-viewport::after {{
            content: '';
            position: absolute;
            top: 0;
            left: 0;
            right: 0;
            bottom: 0;
            background: linear-gradient(180deg, 
                rgba(100, 149, 237, 0.2) 0%, 
                rgba(100, 149, 237, 0.1) 50%, 
                rgba(100, 149, 237, 0.2) 100%);
            pointer-events: none;
            border-radius: 1px;
        }}

        .minimap-toggle {{
            position: fixed;
            left: 10px;
            top: 170px;
            background: transparent;
            border: 1px solid rgba(128, 128, 128, 0.3);
            color: var(--reader-text);
            width: 32px;
            height: 32px;
            border-radius: 4px;
            cursor: pointer;
            font-size: 16px;
            display: flex;
            align-items: center;
            justify-content: center;
            box-shadow: 0 2px 5px rgba(0, 0, 0, 0.1);
            z-index: 997;
            transition: all 0.2s;
        }}

        .minimap-toggle:hover {{
            background: rgba(255, 255, 255, 0.9);
            color: #000;
            transform: scale(1.05);
        }}

        .minimap-toggle.active {{
            background: rgba(100, 149, 237, 0.3);
            border-color: rgba(100, 149, 237, 0.6);
        }}

        .minimap-container.hidden {{
            transform: translateX(-100%);
        }}

        .minimap-container.collapsed {{
            width: 40px;
        }}

        .minimap-container.collapsed .minimap-content {{
            transform: scale(0.05);
            margin-left: 5px;
            margin-top: 5px;
        }}

        /* 章节标记 */
        .minimap-chapter-marker {{
            position: absolute;
            left: 0;
            width: 100%;
            height: 2px;
            background: rgba(255, 165, 0, 0.6);
            pointer-events: none;
        }}

        /* 搜索结果标记 */
        .minimap-search-marker {{
            position: absolute;
            left: 0;
            width: 100%;
            height: 2px;
            background: rgba(255, 255, 0, 0.8);
            pointer-events: none;
        }}

        .toolbar.collapsed {{
            transform: translateY(-100%);
            opacity: 0;
        }}

        /* 工具栏收缩按钮容器 */
        .toolbar-toggle-container {{
            position: fixed;
            top: 0;
            left: 50%;
            transform: translateX(-50%);
            z-index: 1001;
            transition: top 0.3s ease;
        }}

        /* 工具栏收缩按钮 */
        .toolbar-toggle-btn {{
            width: 80px;
            height: 24px;
            background: transparent;
            border: 1px solid rgba(128, 128, 128, 0.3);
            color: var(--reader-text);
            cursor: pointer;
            border-radius: 0 0 12px 12px;
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 16px;
            transition: all 0.3s ease;
            padding: 0;
            box-shadow: 0 2px 8px rgba(0, 0, 0, 0.1);
        }}

        .toolbar-toggle-btn:hover {{
            background: rgba(255, 255, 255, 0.9);
            color: #000;
            transform: scale(1.05);
        }}

        #toolbarToggleIcon {{
            transition: transform 0.3s ease;
            user-select: none;
        }}
        
        .toolbar button {{
            padding: 6px 12px;
            background: transparent;
            border: 1px solid rgba(128, 128, 128, 0.3);
            color: var(--reader-text);
            cursor: pointer;
            border-radius: 4px;
            font-size: 14px;
            transition: all 0.2s;
        }}
        
        .toolbar button:hover {{
            background: rgba(255, 255, 255, 0.9);
            color: #000;
        }}
        
        .toolbar button:active {{
            transform: scale(0.98);
        }}
        
        .toolbar select {{
            padding: 6px 12px;
            background: transparent;
            border: 1px solid rgba(128, 128, 128, 0.3);
            color: var(--reader-text);
            border-radius: 4px;
            font-size: 14px;
            cursor: pointer;
            transition: all 0.2s;
        }}

        .toolbar select:hover {{
            background: rgba(255, 255, 255, 0.9);
            color: #000;
        }}
        
        .toolbar label {{
            color: var(--reader-text);
            font-size: 14px;
            display: flex;
            align-items: center;
            gap: 5px;
        }}
        
        .toolbar input[type="range"] {{
            width: 100px;
            cursor: pointer;
        }}
        
        
        
        /* 内容区域 */
        .content {{
            margin-top: 60px;
            padding-bottom: 40px;
        }}
        
        /* 选择文本样式 */
        ::selection {{
            background: rgba(100, 149, 237, 0.3);
        }}

        /* 设置面板 */
        .settings-panel {{
            position: fixed;
            top: 50%;
            left: 50%;
            transform: translate(-50%, -50%);
            background: rgba(255, 255, 255, 0.95);
            border: 1px solid rgba(128, 128, 128, 0.3);
            transition: background 0.3s ease;
            width: 90%;
            max-width: 500px;
            max-height: 80vh;
            overflow-y: auto;
        }}

        .settings-panel:hover {{
            background: rgba(255, 255, 255, 1);
            border-radius: 8px;
            box-shadow: 0 4px 20px rgba(0, 0, 0, 0.3);
            z-index: 2000;
            max-height: 80vh;
            overflow-y: auto;
        }}

        .settings-content {{
            padding: 20px;
        }}

        .settings-content h3 {{
            margin: 0 0 20px 0;
            color: var(--reader-title);
            font-size: 18px;
            border-bottom: 2px solid rgba(128, 128, 128, 0.2);
            padding-bottom: 10px;
        }}

        .settings-close {{
            position: absolute;
            top: 15px;
            right: 15px;
            background: none;
            border: none;
            font-size: 24px;
            cursor: pointer;
            color: var(--reader-text);
            width: 30px;
            height: 30px;
            display: flex;
            align-items: center;
            justify-content: center;
            border-radius: 4px;
        }}

        .settings-close:hover {{
            background: rgba(255, 255, 255, 0.9);
            color: #000;
            border-radius: 4px;
        }}

        .setting-item {{
            margin-bottom: 15px;
            display: flex;
            align-items: center;
            justify-content: space-between;
        }}

        .setting-item label {{
            font-size: 14px;
            color: var(--reader-text);
            min-width: 80px;
        }}

        .setting-item select,
        .setting-item input[type="range"],
        .setting-item input[type="color"] {{
            flex: 1;
            margin-left: 10px;
        }}

        .toggle-btn {{
            width: 40px;
            height: 40px;
            border: 2px solid rgba(128, 128, 128, 0.3);
            background: transparent;
            color: var(--reader-text);
            border-radius: 4px;
            cursor: pointer;
            font-size: 16px;
            font-weight: bold;
            transition: all 0.2s;
        }}

        .toggle-btn:hover {{
            background: rgba(255, 255, 255, 0.9);
            color: #000;
        }}

        .toggle-btn.active {{
            background: rgba(100, 149, 237, 0.3);
            border-color: rgba(100, 149, 237, 0.6);
        }}

        .setting-actions {{
            display: flex;
            gap: 10px;
            margin-top: 20px;
            padding-top: 20px;
            border-top: 1px solid rgba(128, 128, 128, 0.2);
        }}

        .setting-actions button {{
            flex: 1;
            padding: 8px 16px;
            border: 1px solid rgba(128, 128, 128, 0.3);
            background: transparent;
            color: var(--reader-text);
            border-radius: 4px;
            cursor: pointer;
        }}

        .setting-actions button:hover {{
            background: rgba(255, 255, 255, 0.9);
            color: #000;
        }}

        /* 笔记和高亮 */
        .notes-tabs {{
            display: flex;
            border-bottom: 1px solid rgba(128, 128, 128, 0.2);
            margin-bottom: 15px;
        }}

        .tab-btn {{
            flex: 1;
            padding: 10px;
            background: none;
            border: none;
            border-bottom: 2px solid transparent;
            color: var(--reader-text);
            cursor: pointer;
            font-size: 14px;
        }}

        .tab-btn:hover {{
            background: rgba(128, 128, 128, 0.05);
        }}

        .tab-btn.active {{
            border-bottom-color: rgba(100, 149, 237, 0.6);
            color: rgba(100, 149, 237, 1);
        }}

        .notes-content {{
            min-height: 200px;
        }}

        .notes-list {{
            max-height: 300px;
            overflow-y: auto;
            margin-top: 10px;
        }}

        .notes-hint {{
            text-align: center;
            color: rgba(128, 128, 128, 0.7);
            font-size: 12px;
            margin-top: 20px;
        }}

        .note-item {{
            padding: 10px;
            background: rgba(128, 128, 128, 0.05);
            border-radius: 4px;
            margin-bottom: 8px;
            font-size: 13px;
        }}

        .note-item:hover {{
            background: rgba(128, 128, 128, 0.1);
        }}

        .note-text {{
            margin-bottom: 5px;
        }}

        .note-time {{
            font-size: 11px;
            color: rgba(128, 128, 128, 0.7);
        }}

        .note-delete {{
            float: right;
            cursor: pointer;
            color: rgba(255, 0, 0, 0.6);
            font-size: 14px;
        }}

        .note-delete:hover {{
            color: rgba(255, 0, 0, 1);
        }}

        #noteInput {{
            width: 100%;
            padding: 10px;
            border: 1px solid rgba(128, 128, 128, 0.3);
            border-radius: 4px;
            background: {settings['background']};
            color: var(--reader-text);
            font-family: inherit;
            font-size: 14px;
            resize: vertical;
        }}

        .add-btn {{
            width: 100%;
            padding: 10px;
            margin-top: 10px;
            background: transparent;
            border: 1px solid rgba(128, 128, 128, 0.3);
            color: var(--reader-text);
            border-radius: 4px;
            cursor: pointer;
            font-size: 14px;
        }}

        .add-btn:hover {{
            background: rgba(255, 255, 255, 0.9);
            color: #000;
        }}

        /* 位置跳转弹窗专用样式 */
        .position-input {{
            background: rgba(255, 255, 255, 0.1);
            border: 1px solid rgba(255, 255, 255, 0.3);
            color: #fff;
            padding: 8px 12px;
            border-radius: 4px;
            font-size: 14px;
            width: 100px;
            transition: all 0.2s ease;
            outline: none;
        }}

        .position-input:focus {{
            background: rgba(255, 255, 255, 0.15);
            border-color: rgba(66, 153, 225, 0.8);
            box-shadow: 0 0 0 2px rgba(66, 153, 225, 0.2);
        }}

        .position-input::placeholder {{
            color: rgba(255, 255, 255, 0.6);
        }}

        .jump-btn {{
            background: rgba(66, 153, 225, 0.8);
            color: white;
            border: none;
            padding: 8px 16px;
            border-radius: 4px;
            cursor: pointer;
            font-size: 14px;
            transition: all 0.2s ease;
            margin-left: 8px;
        }}

        .jump-btn:hover {{
            background: rgba(66, 153, 225, 1);
            transform: translateY(-1px);
            box-shadow: 0 2px 8px rgba(66, 153, 225, 0.3);
        }}

        .quick-jump-buttons {{
            display: flex;
            gap: 8px;
            margin-top: 8px;
        }}

        .quick-jump-btn {{
            background: rgba(72, 187, 120, 0.8);
            color: white;
            border: none;
            padding: 6px 12px;
            border-radius: 4px;
            cursor: pointer;
            font-size: 12px;
            min-width: 40px;
            transition: all 0.2s ease;
        }}

        .quick-jump-btn:hover {{
            background: rgba(72, 187, 120, 1);
            transform: translateY(-1px);
            box-shadow: 0 2px 8px rgba(72, 187, 120, 0.3);
        }}

        /* 拖放区域样式 */
        .drop-zone {{
            border: 2px dashed rgba(128, 128, 128, 0.3) !important;
            border-radius: 8px !important;
            padding: 10px 10px !important;
            text-align: center !important;
            background: rgba(128, 128, 128, 0.05) !important;
            cursor: pointer !important;
            transition: all 0.3s ease !important;
            position: relative !important;
            min-height: 120px !important;
            width: 100% !important;
            box-sizing: border-box !important;
            display: block !important;
            margin: 10px 0 !important;
        }}

        .drop-zone:hover {{
            border-color: rgba(100, 149, 237, 0.6);
            background: rgba(100, 149, 237, 0.1);
        }}

        .drop-zone.dragover {{
            border-color: rgba(100, 149, 237, 1);
            background: rgba(100, 149, 237, 0.2);
            transform: scale(1.02);
        }}

        .drop-zone-content {{
            pointer-events: none !important;
            position: relative !important;
            z-index: 1 !important;
        }}

        .drop-icon {{
            font-size: 48px !important;
            margin-bottom: 10px !important;
            opacity: 0.6 !important;
            display: block !important;
        }}

        .drop-hint {{
            font-size: 12px !important;
            color: rgba(128, 128, 128, 0.7) !important;
            margin-top: 5px !important;
            display: block !important;
        }}

        .drop-zone input[type="file"] {{
            position: absolute !important;
            top: 0 !important;
            left: 0 !important;
            width: 100% !important;
            height: 100% !important;
            opacity: 0 !important;
            cursor: pointer !important;
            pointer-events: all !important;
            z-index: 2 !important;
            margin: 0 !important;
            padding: 0 !important;
            border: none !important;
            background: transparent !important;
        }}

        /* 高亮样式 */
        .highlight {{
            background-color: rgba(255, 255, 0, 0.4);
            cursor: pointer;
        }}

        .highlight.active {{
            background-color: rgba(255, 255, 0, 0.7);
        }}

        /* 笔记锚点：在正文中某位置显示一个可点击的笔记图标 */
        .note-anchor {{
            cursor: pointer;
        }}
        .note-anchor .note-marker {{
            font-size: 0.8em;
            color: #e67e22;
            vertical-align: super;
            margin-left: 2px;
            padding: 0 2px;
            border-radius: 3px;
            background: rgba(230, 126, 34, 0.15);
            pointer-events: none;
        }}

        /* 笔记编辑/查看弹窗 */
        #notePopover {{
            position: fixed;
            z-index: 3200;
            width: 280px;
            background: #fff;
            color: #222;
            border: 1px solid #ccc;
            border-radius: 8px;
            box-shadow: 0 6px 24px rgba(0,0,0,0.25);
            padding: 12px;
            display: none;
            font-size: 14px;
        }}
        #notePopover .np-quote {{
            font-size: 12px;
            color: #888;
            border-left: 3px solid #e67e22;
            padding-left: 8px;
            margin-bottom: 8px;
            max-height: 80px;
            overflow: auto;
            white-space: pre-wrap;
            word-break: break-word;
        }}
        #notePopover textarea.np-input {{
            width: 100%;
            box-sizing: border-box;
            min-height: 64px;
            resize: vertical;
            margin-bottom: 8px;
        }}
        #notePopover .np-text {{
            white-space: pre-wrap;
            word-break: break-word;
            margin-bottom: 8px;
        }}
        #notePopover .np-actions {{
            display: flex;
            justify-content: flex-end;
            gap: 8px;
        }}
        #notePopover button {{
            cursor: pointer;
            border: 1px solid #ccc;
            background: #f4f4f4;
            border-radius: 4px;
            padding: 4px 12px;
        }}
        #notePopover button.np-primary {{
            background: #e67e22;
            color: #fff;
            border-color: #e67e22;
        }}

        /* 笔记列表中引用的原文 */
        .note-quote {{
            font-size: 12px;
            color: #e67e22;
            border-left: 3px solid #e67e22;
            padding-left: 6px;
            margin-bottom: 4px;
            font-style: italic;
            word-break: break-word;
        }}

        /* 动画 */
        @keyframes fadeInOut {{
            0% {{
                opacity: 0;
                transform: translateX(-50%) translateY(-20px);
            }}
            15% {{
                opacity: 1;
                transform: translateX(-50%) translateY(0);
            }}
            85% {{
                opacity: 1;
            }}
            100% {{
                opacity: 0;
            }}
        }}
        
        /* 主题管理面板样式 */
        .theme-manager-panel {{
            max-width: 600px;
        }}
        
        .theme-manager-content {{
            display: flex;
            flex-direction: column;
            gap: 20px;
        }}
        
        .current-theme-info {{
            background: rgba(128, 128, 128, 0.05);
            padding: 15px;
            border-radius: 8px;
            border: 1px solid rgba(128, 128, 128, 0.2);
        }}
        
        .current-theme-info h4 {{
            margin: 0 0 10px 0;
            color: var(--reader-title);
        }}
        
        .current-theme-info p {{
            margin: 5px 0;
            font-size: 14px;
        }}
        
        .theme-actions-top {{
            display: flex;
            justify-content: center;
        }}
        
        .themes-list h4 {{
            margin: 0 0 15px 0;
            color: var(--reader-title);
        }}
        
        .theme-item {{
            display: flex;
            align-items: center;
            padding: 10px;
            margin-bottom: 10px;
            background: rgba(128, 128, 128, 0.05);
            border-radius: 8px;
            border: 1px solid rgba(128, 128, 128, 0.2);
        }}
        
        .theme-name {{
            flex: 1;
            font-weight: bold;
            margin-right: 10px;
        }}
        
        .theme-preview {{
            width: 60px;
            height: 30px;
            border-radius: 4px;
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 12px;
            margin-right: 10px;
            border: 1px solid rgba(128, 128, 128, 0.3);
        }}
        
        .theme-actions {{
            display: flex;
            gap: 5px;
        }}
        
        .theme-actions button {{
            padding: 4px 8px;
            font-size: 12px;
            border: 1px solid rgba(128, 128, 128, 0.3);
            background: transparent;
            color: var(--reader-text);
            border-radius: 4px;
            cursor: pointer;
        }}

        .theme-actions button:hover {{
            background: rgba(255, 255, 255, 0.9);
            color: #000;
        }}

        .no-themes {{
            text-align: center;
            color: rgba(128, 128, 128, 0.7);
            padding: 20px;
            font-style: italic;
        }}
        
        /* 夜间模式切换按钮 */
        .night-mode-toggle {{
            position: fixed;
            top: 120px;
            left: 76px;
            transform: translateX(-50%);
            background: transparent;
            border: 1px solid rgba(128, 128, 128, 0.3);
            color: var(--reader-text);
            padding: 8px 16px;
            border-radius: 20px;
            cursor: pointer;
            font-size: 14px;
            display: flex;
            align-items: center;
            gap: 8px;
            box-shadow: 0 2px 5px rgba(0, 0, 0, 0.1);
            z-index: 997;
            transition: all 0.2s;
        }}
        
        .night-mode-toggle:hover {{
            background: rgba(255, 255, 255, 0.9);
            color: #000;
            transform: translateX(-50%) scale(1.05);
        }}
        
        .night-mode-toggle.active {{
            background: #1a1a1a;
            color: #ffd700;
            border-color: #ffd700;
        }}
        
        /* 全屏状态指示器 */
        .fullscreen-indicator {{
            position: fixed;
            top: 10px;
            right: 10px;
            background: rgba(0, 0, 0, 0.7);
            color: white;
            padding: 5px 10px;
            border-radius: 4px;
            font-size: 12px;
            z-index: 3000;
            display: none;
        }}
        
        .fullscreen-indicator.show {{
            display: block;
        }}
        
        /* 增强的阅读统计面板 */
        .reading-stats-enhanced {{
            position: fixed;
            bottom: 140px;
            right: 10px;
            background: transparent;
            padding: 15px;
            border-radius: 8px;
            font-size: 12px;
            box-shadow: 0 4px 12px rgba(0, 0, 0, 0.15);
            z-index: 997;
            border: 1px solid rgba(128, 128, 128, 0.3);
            min-width: 180px;
            transition: background 0.3s ease;
            display:none;
            cursor: pointer;
            user-select: none;
        }}

        .reading-stats-enhanced:hover {{
            background: rgba(255, 255, 255, 0.95);
        }}
        
        .reading-stats-enhanced.show {{
            display: block;
        }}
        
        .reading-stats-enhanced h4 {{
            margin: 0 0 10px 0;
            color: var(--reader-title);
            font-size: 14px;
            border-bottom: 1px solid rgba(128, 128, 128, 0.2);
            padding-bottom: 5px;
        }}
        
        .reading-stats-enhanced p {{
            margin: 5px 0;
            display: flex;
            justify-content: space-between;
        }}
        
        .reading-stats-enhanced .stat-value {{
            font-weight: bold;
            color: var(--reader-title);
        }}
        
        /* 自动滚动控制面板 */
        .auto-scroll-controls {{
            position: fixed;
            bottom: 20px;
            left: 50%;
            transform: translateX(-50%);
            background: transparent;
            padding: 10px 20px;
            border-radius: 25px;
            box-shadow: 0 4px 12px rgba(0, 0, 0, 0.15);
            z-index: 997;
            border: 1px solid rgba(128, 128, 128, 0.3);
            display: none;
            transition: background 0.3s ease;
        }}

        .auto-scroll-controls:hover {{
            background: rgba(255, 255, 255, 0.95);
            align-items: center;
            gap: 15px;
        }}
        
        .auto-scroll-controls.show {{
            display: flex;
        }}
        
        .auto-scroll-controls button {{
            padding: 6px 12px;
            border: 1px solid rgba(128, 128, 128, 0.3);
            background: transparent;
            color: var(--reader-text);
            border-radius: 4px;
            cursor: pointer;
            font-size: 14px;
        }}

        .auto-scroll-controls button:hover {{
            background: rgba(255, 255, 255, 0.9);
            color: #000;
        }}

        .auto-scroll-controls button.active {{
            background: rgba(100, 149, 237, 0.3);
            border-color: rgba(100, 149, 237, 0.6);
        }}
        
        .auto-scroll-controls input[type="range"] {{
            width: 100px;
        }}
        
        .scroll-speed-display {{
            font-size: 14px;
            font-weight: bold;
            color: var(--reader-title);
            min-width: 30px;
            text-align: center;
        }}
        
        /* 朗读控制面板 */
        .speech-controls {{
            position: fixed;
            bottom: 20px;
            left: 50%;
            transform: translateX(-50%);
            background: transparent;
            padding: 10px 20px;
            border-radius: 25px;
            box-shadow: 0 4px 12px rgba(0, 0, 0, 0.15);
            z-index: 997;
            border: 1px solid rgba(128, 128, 128, 0.3);
            display: none;
            transition: background 0.3s ease;
        }}

        .speech-controls:hover {{
            background: rgba(255, 255, 255, 0.95);
            align-items: center;
            gap: 15px;
        }}
        
        .speech-controls.show {{
            display: flex;
        }}
        
        .speech-controls button {{
            padding: 6px 12px;
            border: 1px solid rgba(128, 128, 128, 0.3);
            background: transparent;
            color: var(--reader-text);
            border-radius: 4px;
            cursor: pointer;
            font-size: 14px;
        }}

        .speech-controls button:hover {{
            background: rgba(255, 255, 255, 0.9);
            color: #000;
        }}

        .speech-controls button.active {{
            background: rgba(100, 149, 237, 0.3);
            border-color: rgba(100, 149, 237, 0.6);
        }}
        
        .speech-controls select {{
            padding: 6px 10px;
            border: 1px solid rgba(128, 128, 128, 0.3);
            background: {settings['background']};
            color: var(--reader-text);
            border-radius: 4px;
            font-size: 14px;
        }}
        
        .speech-controls input[type="range"] {{
            width: 100px;
        }}
        
        .speech-status {{
            font-size: 14px;
            font-weight: bold;
            color: var(--reader-title);
            min-width: 80px;
            text-align: center;
        }}

        /* 滚动条样式 */
        ::-webkit-scrollbar {{
            width: 10px;
        }}
        
        ::-webkit-scrollbar-track {{
            background: rgba(128, 128, 128, 0.1);
        }}
        
        ::-webkit-scrollbar-thumb {{
            background: rgba(128, 128, 128, 0.3);
            border-radius: 5px;
        }}
        
        ::-webkit-scrollbar-thumb:hover {{
            background: rgba(128, 128, 128, 0.5);
        }}
        
        /* 翻页功能样式 */
        .pagination-container {{
            position: relative;
            width: 100%;
            height: calc(100vh - 160px); /* 减去工具栏和其他元素的高度 */
            overflow: hidden;
            margin-top: 60px;
            background-color: {settings['background']};
            color: var(--reader-text);
            font-family: {settings['font_family']};
            font-size: {settings['font_size']}px;
            line-height: {settings['line_height']};
            font-weight: {settings['font_weight']};
            font-style: {settings['font_style']};
            text-decoration: {settings['text_decoration']};
            letter-spacing: {settings['letter_spacing']}px;
            word-spacing: {settings['word_spacing']}px;
            text-align: {settings['text_align']};
        }}
        
        .page-content {{
            position: absolute;
            top: 0;
            left: 0;
            width: 100%;
            height: 100%;
            padding: 40px;
            box-sizing: border-box;
            background-color: {settings['background']};
            color: var(--reader-text);
            font-family: {settings['font_family']};
            font-size: {settings['font_size']}px;
            line-height: {settings['line_height']};
            font-weight: {settings['font_weight']};
            font-style: {settings['font_style']};
            text-decoration: {settings['text_decoration']};
            letter-spacing: {settings['letter_spacing']}px;
            word-spacing: {settings['word_spacing']}px;
            text-align: {settings['text_align']};
            overflow-y: auto;
        }}
        
        .page {{
            width: 100%;
            height: 100%;
            box-sizing: border-box;
            overflow: hidden;
        }}
        
        .page h1 {{
            color: var(--reader-title);
            font-size: 2em;
            margin: 1em 0 0.5em 0;
            font-weight: bold;
        }}
        
        .page h2 {{
            color: var(--reader-title);
            font-size: 1.5em;
            margin: 0.8em 0 0.4em 0;
            font-weight: bold;
        }}
        
        .page h3 {{
            color: var(--reader-title);
            font-size: 1.2em;
            margin: 0.6em 0 0.3em 0;
            font-weight: bold;
        }}
        
        .page p {{
            margin: 0.8em 0;
            text-align: justify;
            text-indent: 2em;
            overflow-y: auto;
            background: {settings['background']};
            color: var(--reader-text);
            font-family: {settings['font_family']};
            font-size: {settings['font_size']}px;
            line-height: {settings['line_height']};
        }}
        
        /* 翻页效果 - 滑动 */
        .page-content.slide-effect {{
            animation: slideEffect 0.3s ease-in-out;
        }}
        
        @keyframes slideEffect {{
            0% {{
                transform: translateX(100%);
                opacity: 0;
            }}
            100% {{
                transform: translateX(0);
                opacity: 1;
            }}
        }}
        
        /* 翻页效果 - 淡入淡出 */
        .page-content.fade-effect {{
            animation: fadeEffect 0.3s ease-in-out;
        }}
        
        @keyframes fadeEffect {{
            0% {{
                opacity: 0;
            }}
            100% {{
                opacity: 1;
            }}
        }}
        
        /* 翻页效果 - 翻转 */
        .page-content.flip-effect {{
            animation: flipEffect 0.6s ease-in-out;
            transform-style: preserve-3d;
        }}
        
        @keyframes flipEffect {{
            0% {{
                transform: rotateY(180deg);
            }}
            100% {{
                transform: rotateY(0deg);
            }}
        }}
        
        /* 翻页效果 - 仿真翻页 */
        .page-content.realistic-flip {{
            position: relative;
            transform-style: preserve-3d;
            transition: transform 0.8s cubic-bezier(0.25, 0.46, 0.45, 0.94);
        }}
        
        .page-content.realistic-flip-left {{
            transform-origin: right bottom;
            transform: rotateY(0deg);
            animation: realisticFlipLeft 0.8s cubic-bezier(0.25, 0.46, 0.45, 0.94);
        }}
        
        .page-content.realistic-flip-right {{
            transform-origin: left bottom;
            transform: rotateY(0deg);
            animation: realisticFlipRight 0.8s cubic-bezier(0.25, 0.46, 0.45, 0.94);
        }}
        
        /* 3D书籍翻页效果 - 融合test.html的优秀设计 */
        .page-content.book-flip {{
            position: relative;
            width: 100%;
            height: 100%;
            transform-style: preserve-3d;
            transform-origin: left center;
            transition: transform 1s ease;
            cursor: pointer;
            backface-visibility: hidden;
        }}
        
        .page-content.book-flip-next {{
            transform: rotateY(-180deg);
        }}
        
        .page-content.book-flip-prev {{
            transform: rotateY(0deg);
        }}
        
        /* 书页容器 */
        .book-container {{
            position: relative;
            width: 100%;
            height: 100%;
            perspective: 2000px;
        }}
        
        /* 页面样式 */
        .book-page {{
            position: absolute;
            width: 100%;
            height: 100%;
            background: inherit;
            color: inherit;
            padding: 40px;
            backface-visibility: hidden;
            box-shadow: inset 0 0 25px rgba(0, 0, 0, 0.12);
            overflow-y: auto;
        }}
        
        .book-page.front {{
            background: linear-gradient(to right, 
                {settings['background']} 95%, 
                rgba(0,0,0,0.05) 100%);
        }}
        
        .book-page.back {{
            transform: rotateY(180deg);
            background: linear-gradient(to left, 
                {settings['background']} 95%, 
                rgba(0,0,0,0.05) 100%);
        }}
        
        /* 3D书页容器 */
        .book-3d-container {{
            position: relative;
            width: 100%;
            height: 100%;
            transform-style: preserve-3d;
            perspective: 1500px;
        }}
        
        /* 书页背面 */
        .page-back {{
            position: absolute;
            top: 0;
            left: 0;
            width: 100%;
            height: 100%;
            transform: rotateY(180deg);
            backface-visibility: hidden;
            background: inherit;
            color: inherit;
        }}
        
        
        
        /* 自然的3D书页弯曲效果 */
        .page-curve {{
            position: absolute;
            top: 0;
            width: 100%;
            height: 100%;
            background: 
                radial-gradient(ellipse at right center, 
                    rgba(0,0,0,0.3) 0%, 
                    rgba(0,0,0,0.15) 30%, 
                    rgba(0,0,0,0.08) 60%, 
                    transparent 100%),
                linear-gradient(90deg, 
                    transparent 0%, 
                    rgba(0,0,0,0.02) 30%, 
                    rgba(0,0,0,0.08) 50%, 
                    rgba(0,0,0,0.15) 70%,
                    rgba(0,0,0,0.08) 85%,
                    transparent 100%);
            pointer-events: none;
            opacity: 0;
            transition: opacity 0.6s cubic-bezier(0.4, 0.0, 0.2, 1);
            border-radius: 0 2px 2px 0;
            mix-blend-mode: multiply;
        }}
        
        .page-curve.active {{
            opacity: 1;
            animation: pageCurveNaturalAnimation 1.6s cubic-bezier(0.4, 0.0, 0.2, 1);
        }}
        
        @keyframes pageCurveNaturalAnimation {{
            0% {{ opacity: 0; transform: scaleX(1); }}
            10% {{ opacity: 0.3; transform: scaleX(1.01); }}
            30% {{ opacity: 0.8; transform: scaleX(1.02); }}
            50% {{ opacity: 1; transform: scaleX(1.03); }}
            70% {{ opacity: 0.8; transform: scaleX(1.02); }}
            90% {{ opacity: 0.3; transform: scaleX(1.01); }}
            100% {{ opacity: 0; transform: scaleX(1); }}
        }}
        
        /* 3D书页阴影效果 */
        .page-book-shadow {{
            position: absolute;
            top: 0;
            width: 100%;
            height: 100%;
            pointer-events: none;
            z-index: 10;
            transition: all 0.4s ease;
        }}
        
        .page-book-shadow-next {{
            background: 
                radial-gradient(ellipse at right bottom, 
                    rgba(0,0,0,0.6) 0%, 
                    rgba(0,0,0,0.4) 30%, 
                    rgba(0,0,0,0.2) 60%, 
                    rgba(0,0,0,0.1) 80%, 
                    transparent 100%),
                linear-gradient(to left, 
                    rgba(0,0,0,0.3) 0%, 
                    rgba(0,0,0,0.2) 20%, 
                    rgba(0,0,0,0.15) 40%, 
                    rgba(0,0,0,0.1) 60%, 
                    rgba(0,0,0,0.05) 80%, 
                    transparent 100%);
            opacity: 0;
            transition: opacity 0.4s ease;
            mix-blend-mode: multiply;
        }}
        
        .page-book-shadow-prev {{
            background: 
                radial-gradient(ellipse at left bottom, 
                    rgba(0,0,0,0.6) 0%, 
                    rgba(0,0,0,0.4) 30%, 
                    rgba(0,0,0,0.2) 60%, 
                    rgba(0,0,0,0.1) 80%, 
                    transparent 100%),
                linear-gradient(to right, 
                    rgba(0,0,0,0.3) 0%, 
                    rgba(0,0,0,0.2) 20%, 
                    rgba(0,0,0,0.15) 40%, 
                    rgba(0,0,0,0.1) 60%, 
                    rgba(0,0,0,0.05) 80%, 
                    transparent 100%);
            opacity: 0;
            transition: opacity 0.4s ease;
            mix-blend-mode: multiply;
        }}
        
        /* 自然的页面光泽效果 */
        .page-gloss {{
            position: absolute;
            top: 0;
            width: 100%;
            height: 100%;
            background: 
                radial-gradient(ellipse at 30% 30%, 
                    rgba(255,255,255,0.3) 0%, 
                    rgba(255,255,255,0.15) 40%, 
                    rgba(255,255,255,0.05) 70%, 
                    transparent 100%),
                linear-gradient(135deg, 
                    transparent 0%, 
                    rgba(255,255,255,0.08) 20%, 
                    rgba(255,255,255,0.15) 40%, 
                    rgba(255,255,255,0.08) 60%, 
                    rgba(255,255,255,0.03) 80%,
                    transparent 100%);
            pointer-events: none;
            opacity: 0;
            transition: opacity 0.8s cubic-bezier(0.4, 0.0, 0.2, 1);
            mix-blend-mode: overlay;
            filter: blur(0.5px);
        }}
        
        .page-gloss.active {{
            opacity: 1;
            animation: pageGlossNaturalAnimation 1.6s cubic-bezier(0.4, 0.0, 0.2, 1);
        }}
        
        @keyframes pageGlossNaturalAnimation {{
            0% {{ opacity: 0; transform: translateY(0); }}
            15% {{ opacity: 0.2; transform: translateY(-2px); }}
            35% {{ opacity: 0.6; transform: translateY(-4px); }}
            50% {{ opacity: 0.8; transform: translateY(-5px); }}
            65% {{ opacity: 0.6; transform: translateY(-4px); }}
            85% {{ opacity: 0.2; transform: translateY(-2px); }}
            100% {{ opacity: 0; transform: translateY(0); }}
        }}
        
        .page-book-shadow-next.active {{
            opacity: 1;
        }}
        
        .page-book-shadow-prev.active {{
            opacity: 1;
        }}
        
        /* 书页厚度效果 */
        .page-thickness {{
            position: absolute;
            top: 0;
            width: 3px;
            height: 100%;
            background: linear-gradient(to right, 
                rgba(0,0,0,0.3) 0%, 
                rgba(0,0,0,0.1) 50%, 
                transparent 100%);
            opacity: 0;
            transition: opacity 0.3s ease;
        }}
        
        .page-thickness-right {{
            right: 0;
        }}
        
        .page-thickness-left {{
            left: 0;
        }}
        
        .page-thickness.active {{
            opacity: 1;
        }}
        
        /* 仿真翻页阴影效果 */
        .page-shadow {{
            position: absolute;
            top: 0;
            width: 100%;
            height: 100%;
            pointer-events: none;
            z-index: 10;
        }}
        
        .page-shadow-left {{
            left: 0;
            background: linear-gradient(to right, 
                rgba(0,0,0,0.3) 0%, 
                rgba(0,0,0,0.15) 20%, 
                rgba(0,0,0,0.05) 40%, 
                rgba(0,0,0,0) 100%);
            opacity: 0;
            transition: opacity 0.3s ease;
        }}
        
        .page-shadow-right {{
            right: 0;
            background: linear-gradient(to left, 
                rgba(0,0,0,0.3) 0%, 
                rgba(0,0,0,0.15) 20%, 
                rgba(0,0,0,0.05) 40%, 
                rgba(0,0,0,0) 100%);
            opacity: 0;
            transition: opacity 0.3s ease;
        }}
        
        .page-shadow-left.active {{
            opacity: 1;
        }}
        
        .page-shadow-right.active {{
            opacity: 1;
        }}
        
        /* 翻页时的页面背面 */
        .page-back {{
            position: absolute;
            top: 0;
            left: 0;
            width: 100%;
            height: 100%;
            backface-visibility: hidden;
            transform: rotateY(180deg);
            background: {settings['background']};
            border: 1px solid rgba(128, 128, 128, 0.2);
            box-shadow: 0 0 10px rgba(0, 0, 0, 0.1);
        }}
        
        /* 仿真翻页动画 */
        @keyframes realisticFlipLeft {{
            0% {{
                transform: rotateY(0deg);
            }}
            100% {{
                transform: rotateY(-180deg);
            }}
        }}
        
        @keyframes realisticFlipRight {{
            0% {{
                transform: rotateY(0deg);
            }}
            100% {{
                transform: rotateY(180deg);
            }}
        }}
        
        .page-content.realistic-flip-left-animation {{
            animation: realisticFlipLeft 0.6s cubic-bezier(0.645, 0.045, 0.355, 1);
        }}
        
        .page-content.realistic-flip-right-animation {{
            animation: realisticFlipRight 0.6s cubic-bezier(0.645, 0.045, 0.355, 1);
        }}
        
        /* 翻页控制按钮 */
        .pagination-controls {{
            position: fixed;
            bottom: 20px;
            left: 50%;
            transform: translateX(-50%);
            display: flex;
            align-items: center;
            gap: 15px;
            background: transparent;
            padding: 10px 20px;
            border-radius: 25px;
            box-shadow: 0 4px 12px rgba(0, 0, 0, 0.15);
            transition: background 0.3s ease;
        }}

        .pagination-controls:hover {{
            background: rgba(255, 255, 255, 0.95);
            z-index: 997;
            border: 1px solid rgba(128, 128, 128, 0.3);
        }}
        
        .pagination-controls button {{
            padding: 8px 16px;
            border: 1px solid rgba(128, 128, 128, 0.3);
            background: transparent;
            color: var(--reader-text);
            border-radius: 4px;
            cursor: pointer;
            font-size: 14px;
            transition: all 0.2s;
        }}

        .pagination-controls button:hover {{
            background: rgba(255, 255, 255, 0.9);
            color: #000;
        }}
        
        .pagination-controls button:hover {{
            background: rgba(128, 128, 128, 0.1);
        }}
        
        .pagination-controls button:disabled {{
            opacity: 0.5;
            cursor: not-allowed;
        }}
        
        .pagination-controls button:disabled:hover {{
            background: {settings['background']};
        }}
        
        .page-info {{
            font-size: 14px;
            color: var(--reader-text);
            min-width: 80px;
            text-align: center;
        }}
        
        .page-jump {{
            display: flex;
            align-items: center;
            gap: 5px;
        }}
        
        .page-jump input {{
            width: 50px;
            padding: 4px 8px;
            border: 1px solid rgba(128, 128, 128, 0.3);
            background: {settings['background']};
            color: var(--reader-text);
            border-radius: 4px;
            font-size: 14px;
            text-align: center;
        }}
        
        /* 翻页设置面板 */
        .pagination-settings {{
            position: fixed;
            top: 50%;
            left: 50%;
            transform: translate(-50%, -50%);
            background: rgba(255, 255, 255, 0.95);
            border: 1px solid rgba(128, 128, 128, 0.3);
            border-radius: 8px;
            box-shadow: 0 4px 20px rgba(0, 0, 0, 0.3);
            z-index: 2000;
            transition: background 0.3s ease;
            display: none;
        }}

        .pagination-settings:hover {{
            background: rgba(255, 255, 255, 1);
        }}

        .pagination-settings.show {{
            display: block;
            width: 90%;
            max-width: 400px;
        }}
        
        .pagination-settings.show {{
            display: block;
        }}
        
        .pagination-settings-content {{
            padding: 20px;
        }}
        
        .pagination-settings h3 {{
            margin: 0 0 20px 0;
            color: var(--reader-title);
            font-size: 18px;
            border-bottom: 2px solid rgba(128, 128, 128, 0.2);
            padding-bottom: 10px;
        }}
        
        .pagination-settings-close {{
            position: absolute;
            top: 15px;
            right: 15px;
            background: none;
            border: none;
            font-size: 24px;
            cursor: pointer;
            color: var(--reader-text);
            width: 30px;
            height: 30px;
            display: flex;
            align-items: center;
            justify-content: center;
            border-radius: 4px;
        }}
        
        .pagination-settings-close:hover {{
            background: rgba(255, 255, 255, 0.9);
            color: #000;
            border-radius: 4px;
        }}
        
        .setting-item {{
            margin-bottom: 15px;
        }}
        
        .setting-item label {{
            display: block;
            margin-bottom: 5px;
            font-size: 14px;
            color: var(--reader-text);
        }}
        
        .setting-item select {{
            width: 100%;
            padding: 8px;
            border: 1px solid rgba(128, 128, 128, 0.3);
            background: transparent;
            color: var(--reader-text);
            border-radius: 4px;
            font-size: 14px;
        }}

        .setting-item select:hover {{
            background: rgba(255, 255, 255, 0.9);
            color: #000;
        }}
        
        .setting-actions {{
            display: flex;
            gap: 10px;
            margin-top: 20px;
        }}
        
        .setting-actions button {{
            flex: 1;
            padding: 8px 16px;
            border: 1px solid rgba(128, 128, 128, 0.3);
            background: transparent;
            color: var(--reader-text);
            border-radius: 4px;
            cursor: pointer;
        }}

        .setting-actions button:hover {{
            background: rgba(255, 255, 255, 0.9);
            color: #000;
        }}
        
        /* 翻页模式切换按钮 */
        .pagination-mode-toggle {{
            position: fixed;
            top: 70px;
            left: 20px;
            background: transparent;
            border: 1px solid rgba(128, 128, 128, 0.3);
            color: var(--reader-text);
            padding: 8px 16px;
            border-radius: 20px;
            cursor: pointer;
            font-size: 14px;
            display: flex;
            align-items: center;
            gap: 8px;
            box-shadow: 0 2px 5px rgba(0, 0, 0, 0.1);
            z-index: 997;
            transition: all 0.2s;
        }}
        
        .pagination-mode-toggle:hover {{
            background: rgba(255, 255, 255, 0.9);
            color: #000;
            transform: scale(1.05);
        }}
        
        .pagination-mode-toggle.active {{
            background: rgba(100, 149, 237, 0.3);
            border-color: rgba(100, 149, 237, 0.6);
        }}
        
        /* 隐藏滚动条（翻页模式） */
        .pagination-mode .page-content::-webkit-scrollbar {{
            display: none;
        }}
        
        .pagination-mode .page-content {{
            -ms-overflow-style: none;
            scrollbar-width: none;
        }}
        
        /* 书库面板样式 */
        .book-library-panel {{
            width: 90%;
            max-width: 800px;
            max-height: 80vh;
            overflow-y: auto;
        }}
        
        /* 书库面板悬停样式 - 只保留视觉效果 */
        .book-library-panel:hover {{
            background: rgba(255, 255, 255, 1);
            border-radius: 8px;
            box-shadow: 0 4px 20px rgba(0, 0, 0, 0.3);
            z-index: 2000;
        }}
        
        /* 文件导入面板悬停样式 - 只保留视觉效果 */
        #fileImportPanel:hover {{
            background: rgba(255, 255, 255, 1);
            border-radius: 8px;
            box-shadow: 0 4px 20px rgba(0, 0, 0, 0.3);
            z-index: 2000;
        }}
        
        /* 进度同步面板悬停样式 - 只保留视觉效果 */
        #progressSyncPanel:hover {{
            background: rgba(255, 255, 255, 1);
            border-radius: 8px;
            box-shadow: 0 4px 20px rgba(0, 0, 0, 0.3);
            z-index: 2000;
        }}
        
        .library-tabs {{
            display: flex;
            border-bottom: 1px solid rgba(128, 128, 128, 0.3);
            margin-bottom: 20px;
        }}
        
        .library-tabs .tab-btn {{
            flex: 1;
            padding: 10px;
            background: none;
            border: none;
            border-bottom: 2px solid transparent;
            color: var(--reader-text);
            cursor: pointer;
            font-size: 14px;
        }}
        
        .library-tabs .tab-btn:hover {{
            background: rgba(128, 128, 128, 0.05);
        }}
        
        .library-tabs .tab-btn.active {{
            border-bottom-color: rgba(100, 149, 237, 0.6);
            color: rgba(100, 149, 237, 1);
        }}
        
        .library-content {{
            min-height: 300px;
        }}
        
        .library-actions {{
            display: flex;
            gap: 10px;
            margin-bottom: 15px;
            padding-bottom: 10px;
            border-bottom: 1px solid rgba(128, 128, 128, 0.2);
        }}
        
        .library-actions button {{
            padding: 6px 2px;
            background: transparent;
            border: 1px solid rgba(128, 128, 128, 0.3);
            color: var(--reader-text);
            border-radius: 4px;
            cursor: pointer;
            font-size: 14px;
            height: 30px;
            width: 90px;
            margin: 10px;
        }}
        
        .library-actions button:hover {{
            background: rgba(255, 255, 255, 0.9);
            color: #000;
        }}
        
        .library-actions select {{
            appearance: none; -webkit-appearance: none; -moz-appearance: none;
            padding: 6px 26px 6px 10px;
            border: 1px solid rgba(128, 128, 128, 0.3);
            border-radius: 4px;
            background: rgba(128, 128, 128, 0.05) url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 24 24' fill='none' stroke='%23666' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'><path d='M6 9l6 6 6-6'/></svg>") no-repeat right 8px center;
            color: var(--reader-text);
            font-size: 14px;
            cursor: pointer;
            outline: none;
            height: 30px;
            margin-top: 10px;
        }}
        .library-actions select:focus {{ border-color: rgba(128, 128, 128, 0.6); }}
        
        .book-list {{
            max-height: 400px;
            overflow-y: auto;
        }}
        
        .library-pager {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding: 12px 16px;
            border-top: 1px solid rgba(128, 128, 128, 0.1);
        }}
        .library-pager button {{
            padding: 6px 14px;
            border: none;
            background: #2563eb;
            color: #fff;
            border-radius: 6px;
            cursor: pointer;
        }}
        .library-pager button:hover {{ background: #1d4ed8; }}
        .library-pager #apiPageInfo {{ font-size: 13px; color: #8b95a5; }}
        
        .book-item {{
            display: flex;
            align-items: center;
            padding: 12px;
            border-bottom: 1px solid rgba(128, 128, 128, 0.1);
            cursor: pointer;
            transition: background 0.2s;
        }}
        
        .book-item .idx {{
            flex: 0 0 28px;
            text-align: right;
            color: var(--reader-muted, #8b95a5);
            font-size: 13px;
            font-variant-numeric: tabular-nums;
            margin-right: 10px;
            user-select: none;
        }}
        
        .book-item:hover {{
            background: rgba(128, 128, 128, 0.05);
        }}
        
        .book-item:last-child {{
            border-bottom: none;
        }}
        
        .book-cover {{
            width: 40px;
            height: 60px;
            background: rgba(100, 149, 237, 0.2);
            border: 1px solid rgba(100, 149, 237, 0.4);
            border-radius: 4px;
            margin-right: 12px;
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 12px;
            color: var(--reader-text);
        }}
        
        .book-info {{
            flex: 1;
        }}
        
        .book-title {{
            font-weight: bold;
            margin-bottom: 4px;
            color: var(--reader-text);
        }}
        
        .book-meta {{
            font-size: 12px;
            color: rgba(128, 128, 128, 0.8);
        }}
        
        .book-actions {{
            display: flex;
            gap: 8px;
        }}
        
        .book-actions button {{
            padding: 4px 8px;
            background: transparent;
            border: 1px solid rgba(128, 128, 128, 0.3);
            color: var(--reader-text);
            border-radius: 4px;
            cursor: pointer;
            font-size: 12px;
        }}
        
        .book-actions button:hover {{
            background: rgba(255, 255, 255, 0.9);
            color: #000;
        }}
        
        .empty-state {{
            text-align: center;
            padding: 40px;
            color: rgba(128, 128, 128, 0.6);
        }}
        
        /* 段落间距（对应终端阅读器的段落间距调节） */
        #content p,
        #content h1, #content h2, #content h3,
        #content blockquote,
        #content li {{
            margin-bottom: var(--paragraph-spacing, 0px);
        }}
        
        /* 选区工具条「生词本」按钮 */
        .reader-selection-toolbar button[data-act="vocab"] {{
            background: #2e7d32;
            color: #fff;
        }}
        
        /* 查看文件弹窗 */
        .file-view-modal {{
            position: fixed;
            top: 50%;
            left: 50%;
            transform: translate(-50%, -50%);
            width: 90%;
            max-width: 520px;
            background: var(--reader-bg, #fff);
            color: var(--reader-text, #222);
            border-radius: 8px;
            box-shadow: 0 8px 40px rgba(0,0,0,0.35);
            z-index: 2000;
            padding: 20px 22px;
        }}
        .file-view-modal h3 {{
            margin-bottom: 14px;
            font-size: 18px;
        }}
        .file-view-modal .file-info-row {{
            display: flex;
            justify-content: space-between;
            padding: 6px 0;
            border-bottom: 1px solid rgba(128,128,128,0.2);
            font-size: 14px;
            word-break: break-all;
        }}
        .file-view-modal .file-info-row span:first-child {{
            color: rgba(128,128,128,0.8);
            flex: 0 0 auto;
            margin-right: 12px;
        }}
        .file-view-modal .file-info-row span:last-child {{
            text-align: right;
        }}
        .file-view-modal .file-actions {{
            margin-top: 16px;
            display: flex;
            gap: 10px;
            flex-wrap: wrap;
        }}
        .file-view-modal .file-actions button {{
            padding: 8px 14px;
            border: none;
            border-radius: 5px;
            background: rgba(128,128,128,0.25);
            color: inherit;
            cursor: pointer;
        }}
        .file-view-modal .file-actions button:hover {{
            background: rgba(128,128,128,0.4);
        }}
        
        /* 生词本面板 */
        .vocab-panel {{
            position: fixed;
            top: 0;
            right: 0;
            width: 360px;
            height: 100%;
            background: var(--reader-bg, #fff);
            color: var(--reader-text, #222);
            box-shadow: -4px 0 20px rgba(0,0,0,0.3);
            z-index: 1900;
            display: none;
            flex-direction: column;
        }}
        .vocab-panel.show {{
            display: flex;
        }}
        .vocab-panel .vocab-header {{
            display: flex;
            align-items: center;
            justify-content: space-between;
            padding: 14px 16px;
            border-bottom: 1px solid rgba(128,128,128,0.3);
        }}
        .vocab-panel .vocab-header h3 {{
            font-size: 16px;
            margin: 0;
        }}
        .vocab-panel .vocab-close {{
            background: none;
            border: none;
            font-size: 20px;
            cursor: pointer;
            color: inherit;
        }}
        .vocab-panel .vocab-list {{
            flex: 1;
            overflow-y: auto;
            padding: 8px 16px;
        }}
        .vocab-panel .vocab-item {{
            padding: 10px;
            margin-bottom: 8px;
            border-radius: 6px;
            background: rgba(128,128,128,0.12);
            position: relative;
        }}
        .vocab-panel .vocab-item .vocab-word {{
            font-weight: bold;
            font-size: 15px;
        }}
        .vocab-panel .vocab-item .vocab-meta {{
            font-size: 12px;
            color: rgba(128,128,128,0.8);
            margin-top: 4px;
        }}
        .vocab-panel .vocab-item .vocab-trans {{
            font-size: 13px;
            color: #2e7d32;
            margin-top: 4px;
            word-break: break-all;
        }}
        .vocab-panel .vocab-item .vocab-del {{
            position: absolute;
            top: 8px;
            right: 8px;
            background: none;
            border: none;
            cursor: pointer;
            color: rgba(200,60,60,0.9);
            font-size: 14px;
        }}
        .vocab-panel .vocab-empty {{
            padding: 30px;
            text-align: center;
            color: rgba(128,128,128,0.7);
        }}
    </style>
</head>
<body>
    <!-- 老板键 - 百度首页 -->
    <div id="bossModeBaidu" style="display:none;">
        <style>
            #bossModeBaidu {{
                position: fixed;
                top: 0;
                left: 0;
                width: 100%;
                height: 100%;
                background: #fff;
                z-index: 999999;
                font-family: Arial, sans-serif;
            }}
            #bossModeBaidu .baidu-header {{
                background: #fff;
                padding: 10px 20px;
                display: flex;
                align-items: center;
                border-bottom: 1px solid #e8e8e8;
            }}
            #bossModeBaidu .baidu-logo {{
                font-size: 24px;
                font-weight: bold;
                color: #3385ff;
                margin-right: 10px;
            }}
            #bossModeBaidu .baidu-logo span {{
                color: #ff4d4f;
            }}
            #bossModeBaidu .baidu-nav {{
                display: flex;
                gap: 20px;
                margin-left: auto;
                font-size: 14px;
                color: #333;
            }}
            #bossModeBaidu .baidu-nav a {{
                color: #333;
                text-decoration: none;
            }}
            #bossModeBaidu .baidu-nav a:hover {{
                color: #3385ff;
            }}
            #bossModeBaidu .baidu-main {{
                display: flex;
                flex-direction: column;
                align-items: center;
                justify-content: center;
                height: calc(100% - 300px);
                padding-top: 80px;
            }}
            #bossModeBaidu .baidu-main-logo {{
                font-size: 48px;
                font-weight: bold;
                margin-bottom: 30px;
            }}
            #bossModeBaidu .baidu-main-logo span:first-child {{
                color: #3385ff;
            }}
            #bossModeBaidu .baidu-main-logo span:last-child {{
                color: #ff4d4f;
            }}
            #bossModeBaidu .baidu-search-box {{
                width: 600px;
                max-width: 90%;
                display: flex;
                gap: 10px;
            }}
            #bossModeBaidu .baidu-search-box input {{
                flex: 1;
                padding: 12px 16px;
                border: 2px solid #3385ff;
                border-radius: 4px 0 0 4px;
                font-size: 16px;
                outline: none;
            }}
            #bossModeBaidu .baidu-search-box input:focus {{
                border-color: #3385ff;
            }}
            #bossModeBaidu .baidu-search-box button {{
                padding: 12px 30px;
                background: #3385ff;
                color: #fff;
                border: none;
                border-radius: 0 4px 4px 0;
                font-size: 16px;
                cursor: pointer;
                font-weight: bold;
            }}
            #bossModeBaidu .baidu-search-box button:hover {{
                background: #2d7aff;
            }}
            #bossModeBaidu .baidu-footer {{
                position: fixed;
                bottom: 0;
                left: 0;
                width: 100%;
                background: #fff;
                padding: 10px 20px;
                text-align: center;
                font-size: 12px;
                color: #999;
                border-top: 1px solid #e8e8e8;
            }}
        </style>
        <div class="baidu-header">
            <div class="baidu-logo"><span></span></div>
            <div class="baidu-nav">
                <a href="https://news.baidu.com" target="_blank">新闻</a>
                <a href="https://www.hao123.com" target="_blank">hao123</a>
                <a href="https://map.baidu.com" target="_blank">地图</a>
                <a href="https://tieba.baidu.com" target="_blank">贴吧</a>
                <a href="https://video.baidu.com" target="_blank">视频</a>
                <a href="https://image.baidu.com" target="_blank">图片</a>
                <a href="https://pan.baidu.com" target="_blank">网盘</a>
            </div>
        </div>
        <div class="baidu-main">
            <div class="baidu-main-logo">
                <img hidefocus="true" id="s_lg_img" class="index-logo-src" src="https://www.baidu.com/img/PCtm_d9c8750bed0b3c7d089fa7d55720d6cf.png" width="270" height="129" onerror="this.src='//www.baidu.com/img/flexible/logo/pc/index.png';this.onerror=null;" usemap="#mp">
            </div>
            <div class="baidu-search-box">
                <input type="text" id="baiduSearchInput" placeholder="请输入搜索内容" />
                <button onclick="performBaiduSearch()">百度一下</button>
            </div>
        </div>
        <div class="baidu-footer">
            © 2026 Baidu <a href="https://www.baidu.com/duty/" target="_blank" style="color:#999;">使用百度前必读</a> <a href="https://www.baidu.com/licence/" target="_blank" style="color:#999;">意见反馈</a> 京ICP证030173号
        </div>
    </div>

    <!-- 全屏状态指示器 -->
    <div class="fullscreen-indicator" id="fullscreenIndicator">
        <script>document.write(t('browser_reader.fullscreen_indicator'));</script>
    </div>
    
    <!-- 进度条 -->
    <div class="progress-bar">
        <div class="progress-fill" id="progressFill"></div>
    </div>
    
    <!-- 进度信息 -->
    <div class="progress-info" id="progressInfo" onclick="togglePositionJump()" title="{{t('browser_reader.progress_click_title')}}"><script>document.write(t('browser_reader.progress_info'));</script></div>

    <!-- 后端端口指示（右下角"进度"与"阅读统计"之间，端口随故障转移变化时自动刷新） -->
    <div class="backend-port-badge offline" id="backendPortBadge" title="检测后端中…">后端 …</div>

    <!-- 缩略图导航 -->
    <div class="minimap-container" id="minimapContainer">
        <div class="minimap-content" id="minimapContent">
            <div class="minimap-viewport" id="minimapViewport"></div>
        </div>
    </div>

    <!-- 缩略图切换按钮 -->
    <div class="minimap-toggle" id="minimapToggle" onclick="toggleMinimap()" title="{{t('common.thumbnail')}}">
        📍
    </div>

    <!-- 快捷键提示 -->
    <div class="keyboard-hint" id="keyboardHint">
        <h4><script>document.write(t('browser_reader.shortcuts_title'));</script></h4>
        <ul>
            <li><kbd>+</kbd>/<kbd>-</kbd> <script>document.write(t('common.font_size'));</script></li>
            <li><kbd>↑</kbd>/<kbd>↓</kbd> <script>document.write(t('browser_reader.shortcut_page_up_down'));</script></li>
            <li><kbd>PageUp</kbd>/<kbd>PageDown</kbd> <script>document.write(t('browser_reader.shortcut_page_up_down_keys'));</script></li>
            <li><kbd>Home</kbd>/<kbd>End</kbd> <script>document.write(t('browser_reader.shortcut_home_end'));</script></li>
            <li><kbd>c</kbd> <script>document.write(t('common.chapter_toc'));</script></li>
            <li><kbd>s</kbd> <script>document.write(t('common.search'));</script></li>
            <li><kbd>S</kbd> <script>document.write(t('browser_reader.progress_sync'));</script></li>
            <li><kbd>b</kbd> <script>document.write(t('common.bookmark'));</script></li>
            <li><kbd>Ctrl+F</kbd> <script>document.write(t('common.search'));</script></li>
            <li><kbd>F</kbd> <script>document.write(t('common.focus_mode'));</script></li>
            <li><kbd>a</kbd> <script>document.write(t('common.auto_scroll'));</script></li>
            <li><kbd>Space</kbd> <script>document.write(t('browser_reader.shortcut_speech'));</script></li>
            <li><kbd>r</kbd> <script>document.write(t('browser_reader.speech_settings'));</script></li>
            <li><kbd>e</kbd> <script>document.write(t('browser_reader.shortcut_edit'));</script></li>
            <li><kbd>h</kbd> <script>document.write(t('browser_reader.shortcut_hide'));</script></li>
            <li><kbd>Ctrl+G</kbd> <script>document.write(t('common.position_jump'));</script></li>
            <li><kbd>t</kbd> <script>document.write(t('common.font_settings'));</script></li>
            <li><kbd>T</kbd> <script>document.write(t('browser_reader.shortcut_toolbar'));</script></li>
            <li><kbd>n</kbd> <script>document.write(t('browser_reader.shortcut_notes'));</script></li>
            <li><kbd>m</kbd> <script>document.write(t('browser_reader.shortcut_minimap'));</script></li>
            <li><kbd>]</kbd>/<kbd>[</kbd> <script>document.write(t('browser_reader.shortcut_paragraph_spacing'));</script></li>
            <li><kbd>o</kbd> <script>document.write(t('browser_reader.shortcut_view_file'));</script></li>
            <li><kbd>w</kbd> <script>document.write(t('common.vocab'));</script></li>
            <li><kbd>/</kbd> <script>document.write(t('common.boss_key'));</script></li>
            <li><kbd>ESC</kbd> <script>document.write(t('browser_reader.shortcut_escape'));</script></li>
        </ul>
    </div>

    <!-- 阅读统计 -->
    <div class="reading-stats" id="readingStats">
        <p><script>document.write(t('browser_reader.reading_time'));</script> <span id="readingTime">0 秒</span></p>
        <p><script>document.write(t('browser_reader.word_count'));</script> <span id="wordCount">0</span></p>
        <p><script>document.write(t('browser_reader.reading_speed'));</script> <span id="readingSpeed">0 字/分</span></p>
    </div>
    
    <!-- 增强的阅读统计面板 -->
    <div class="reading-stats-enhanced" id="readingStatsEnhanced">
        <h4><script>document.write(t('browser_reader.stats_title'));</script></h4>
        <p><script>document.write(t('browser_reader.stats_total_time'));</script> <span class="stat-value" id="totalReadingTime">0 秒</span></p>
        <p><script>document.write(t('browser_reader.stats_session_time'));</script> <span class="stat-value" id="sessionReadingTime">0 秒</span></p>
        <p><script>document.write(t('browser_reader.stats_total_words'));</script> <span class="stat-value" id="totalWordCount">0</span></p>
        <p><script>document.write(t('browser_reader.stats_progress'));</script> <span class="stat-value" id="readingProgress">0%</span></p>
        <p><script>document.write(t('browser_reader.stats_avg_speed'));</script> <span class="stat-value" id="avgReadingSpeed">0 字/分</span></p>
        <p><script>document.write(t('browser_reader.stats_estimated_time'));</script> <span class="stat-value" id="estimatedTimeLeft">--</span></p>
    </div>
    
    <!-- 夜间模式切换 -->
    <div class="night-mode-toggle" id="nightModeToggle" onclick="toggleNightMode()">
        <span id="nightModeIcon">🌙</span>
        <span id="nightModeText"><script>document.write(t('browser_reader.night_mode'));</script></span>
    </div>
    
    <!-- 翻页模式切换 -->
    <div class="pagination-mode-toggle" id="paginationModeToggle" onclick="togglePaginationMode()">
        <span id="paginationModeIcon">📖</span>
        <span id="paginationModeText"><script>document.write(t('browser_reader.pagination_mode'));</script></span>
    </div>
    
    <!-- 位置跳转弹窗 -->
    <div class="settings-panel" id="positionJumpModal" style="display: none;">
        <div class="settings-content">
            <h3 id="positionJumpTitle"><script>document.write(t('common.position_jump'));</script></h3>
            <button class="settings-close" onclick="closePositionJumpModal()">×</button>
            
            <div class="setting-item">
                <label id="positionJumpInputLabel"><script>document.write(t('browser_reader.position_jump.input_label'));</script></label>
                <input type="number" id="positionJumpInputModal" class="position-input" min="0" max="100" step="0.01" placeholder="{{t('browser_reader.position_jump.input_placeholder')}}">
                <button onclick="jumpToPositionFromModal()" id="positionJumpButton" class="jump-btn" title="{{t('common.jump_to_pos')}}"><script>document.write(t('common.jump'));</script></button>
            </div>
            
            <div class="setting-item">
                <label id="positionJumpQuickLabel"><script>document.write(t('browser_reader.position_jump.quick_jump_label'));</script></label>
                <div class="quick-jump-buttons">
                    <button onclick="quickJumpToFromModal(25)" id="positionJump25" class="quick-jump-btn" title="{{t('browser_reader.position_jump.jump_25')}}"><script>document.write(t('browser_reader.position_jump.jump_25'));</script></button>
                    <button onclick="quickJumpToFromModal(50)" id="positionJump50" class="quick-jump-btn" title="{{t('browser_reader.position_jump.jump_50')}}"><script>document.write(t('browser_reader.position_jump.jump_50'));</script></button>
                    <button onclick="quickJumpToFromModal(75)" id="positionJump75" class="quick-jump-btn" title="{{t('browser_reader.position_jump.jump_75')}}"><script>document.write(t('browser_reader.position_jump.jump_75'));</script></button>
                </div>
            </div>
        </div>
    </div>
    
    <!-- 工具栏 -->
    <div class="toolbar" id="toolbar">
        <button onclick="changeFontSize(-2)">A-</button>
        <button onclick="changeFontSize(2)">A+</button>

        <label>
            <script>document.write(t('browser_reader.theme_label'));</script>
            <select id="themeSelect" onchange="changeTheme(this.value)">
                {theme_options_html}                <option value="custom"{theme_custom_selected}><script>document.write(t('browser_reader.theme_custom'));</script></option>
            </select>
            <button onclick="showThemeManager()" style="margin-left: 5px; padding: 4px 8px; font-size: 12px;"><script>document.write(t('common.theme_manage'));</script></button>
        </label>

        <label>
            <script>document.write(t('browser_reader.line_height_label'));</script>
            <input type="range" id="lineHeightInput" min="1.2" max="2.5" step="0.1" value="{settings['line_height']}" onchange="changeLineHeight(this.value)">
        </label>

        <label>
            <script>document.write(t('browser_reader.paragraph_spacing_label'));</script>
            <input type="range" id="paragraphSpacingInput" min="0" max="40" step="1" value="{settings['paragraph_spacing']}" oninput="setParagraphSpacing(this.value)" onchange="setParagraphSpacing(this.value)">
            <span id="paragraphSpacingValue">0</span> <script>document.write(t('browser_reader.pixel_unit'));</script>
        </label>

        <button onclick="if(checkPermission('settings.write')) toggleFontSettings()"><script>document.write(t('browser_reader.font_button'));</script></button>
        <button onclick="if(checkPermission('bookmark.write')) toggleHighlightMode()"><script>document.write(t('common.highlight'));</script></button>
        <button onclick="if(checkPermission('bookmark.write')) toggleNotesMode()"><script>document.write(t('common.memo'));</script></button>
        <button onclick="if(checkPermission('search.read')) toggleSearch()"><script>document.write(t('common.search'));</script></button>
        <button onclick="toggleAutoScrollPanel()"><script>document.write(t('common.auto_scroll'));</script></button>
        <button onclick="toggleSpeech()"><script>document.write(t('browser_reader.speech_settings'));</script></button>
        <button onclick="if(checkPermission('stats.read')) toggleReadingStats()"><script>document.write(t('common.statistics'));</script></button>
        <button onclick="if(checkPermission('settings.write')) togglePaginationSettings()"><script>document.write(t('common.page_settings'));</script></button>
        <button onclick="toggleFocusMode()"><script>document.write(t('common.focus_mode'));</script></button>
        <button onclick="toggleFullscreen()"><script>document.write(t('common.fullscreen'));</script></button>
        <button onclick="toggleFullWidthReading()" id="fullWidthReadingBtn"><script>document.write(t('browser_reader.full_width_reading'));</script></button>
        <button onclick="scrollToTop()"><script>document.write(t('browser_reader.scroll_to_top'));</script></button>
        <button onclick="scrollToBottom()"><script>document.write(t('common.bottom'));</script></button>
        
        <button onclick="togglePositionJump()" id="positionJumpBtn" title="{{t('common.position_jump')}}"><script>document.write(t('common.position_jump'));</script></button>
        <button onclick="toggleMinimap()" id="minimapToolbarBtn"><script>document.write(t('common.thumbnail'));</script></button>
        <button onclick="toggleTOC()"><script>document.write(t('common.toc'));</script></button>
        <button onclick="if(checkPermission('book.write')) toggleProgressSync()" id="progressSyncBtn"><script>document.write(t('browser_reader.progress_sync'));</script></button>
        <button onclick="if(checkPermission('book.add')) toggleFileImport()" id="fileImportBtn"><script>document.write(t('common.import_file'));</script></button>
        <button onclick="openBookLibrary()" id="bookLibraryBtn"><script>document.write(t('browser_reader.book_library'));</script></button>
        <button onclick="toggleVocabPanel()" id="vocabBtn"><script>document.write(t('common.vocab'));</script></button>
        <button onclick="if(checkPermission('book.read')) showFileView()" id="viewFileBtn"><script>document.write(t('common.view_file'));</script></button>
        {download_toolbar_html}
    </div>

    <!-- 工具栏收缩/展开按钮 -->
    <div class="toolbar-toggle-container" id="toolbarToggleContainer">
        <button class="toolbar-toggle-btn" onclick="toggleToolbar()" title="{{t('browser_reader.toolbar_toggle_title')}}">
            <span id="toolbarToggleIcon">︽</span>
        </button>
    </div>

    <!-- 字体设置面板 -->
    <div class="settings-panel" id="fontSettingsPanel" style="display: none;">
        <div class="settings-content">
            <h3><script>document.write(t('common.font_settings'));</script></h3>
            <button class="settings-close" onclick="toggleFontSettings()">×</button>

            <div class="setting-item">
                <label><script>document.write(t('browser_reader.font_label'));</script></label>
                <select id="fontFamilySelect" onchange="changeFontFamily(this.value)">
                    <option value="system"><script>document.write(t('browser_reader.font_system'));</script></option>
                    <option value="serif"><script>document.write(t('browser_reader.font_serif'));</script></option>
                    <option value="sans-serif"><script>document.write(t('browser_reader.font_sans_serif'));</script></option>
                    <option value="georgia">Georgia</option>
                    <option value="kai"><script>document.write(t('browser_reader.font_kai'));</script></option>
                    <option value="fangsong"><script>document.write(t('browser_reader.font_fangsong'));</script></option>
                    <option value="monospace"><script>document.write(t('browser_reader.font_monospace'));</script></option>
                </select>
            </div>

            <div class="setting-item">
                <label><script>document.write(t('browser_reader.bold_label'));</script></label>
                <button class="toggle-btn" id="boldBtn" onclick="toggleBold()">B</button>
            </div>

            <div class="setting-item">
                <label><script>document.write(t('browser_reader.italic_label'));</script></label>
                <button class="toggle-btn" id="italicBtn" onclick="toggleItalic()">I</button>
            </div>

            <div class="setting-item">
                <label><script>document.write(t('browser_reader.underline_label'));</script></label>
                <button class="toggle-btn" id="underlineBtn" onclick="toggleUnderline()">U</button>
            </div>

            <div class="setting-item">
                <label><script>document.write(t('browser_reader.font_color_label'));</script></label>
                <input type="color" id="fontColorInput" value="{settings['text']}" onchange="changeFontColor(this.value)">
            </div>

            <div class="setting-item">
                <label><script>document.write(t('browser_reader.bg_color_label'));</script></label>
                <input type="color" id="bgColorInput" value="{settings['background']}" onchange="changeBackgroundColor(this.value)">
            </div>

            <div class="setting-item">
                <label><script>document.write(t('browser_reader.letter_spacing_label'));</script></label>
                <input type="range" min="-2" max="5" step="0.5" value="{settings['letter_spacing']}" onchange="changeLetterSpacing(this.value)">
                <span id="letterSpacingValue">{settings['letter_spacing']}</span> <script>document.write(t('browser_reader.pixel_unit'));</script>
            </div>

            <div class="setting-item">
                <label><script>document.write(t('browser_reader.word_spacing_label'));</script></label>
                <input type="range" min="-2" max="10" step="1" value="{settings['word_spacing']}" onchange="changeWordSpacing(this.value)">
                <span id="wordSpacingValue">{settings['word_spacing']}</span> <script>document.write(t('browser_reader.pixel_unit'));</script>
            </div>

            <div class="setting-item">
                <label><script>document.write(t('browser_reader.paragraph_spacing_label'));</script></label>
                <input type="range" id="paragraphSpacingInputPanel" min="0" max="40" step="1" value="{settings['paragraph_spacing']}" oninput="setParagraphSpacing(this.value)" onchange="setParagraphSpacing(this.value)">
                <span id="paragraphSpacingValuePanel">0</span> <script>document.write(t('browser_reader.pixel_unit'));</script>
            </div>

            <div class="setting-item">
                <label><script>document.write(t('browser_reader.alignment_label'));</script></label>
                <select id="textAlignSelect" onchange="changeTextAlign(this.value)">
                    <option value="left"><script>document.write(t('browser_reader.align_left'));</script></option>
                    <option value="center"><script>document.write(t('browser_reader.align_center'));</script></option>
                    <option value="right"><script>document.write(t('browser_reader.align_right'));</script></option>
                    <option value="justify"><script>document.write(t('browser_reader.align_justify'));</script></option>
                </select>
            </div>

            <div class="setting-actions">
                <button onclick="resetFontSettings()"><script>document.write(t('common.reset'));</script></button>
                <button onclick="toggleFontSettings()"><script>document.write(t('common.close'));</script></button>
            </div>
        </div>
    </div>

    <!-- 高亮和笔记面板 -->
    <div class="settings-panel" id="notesPanel" style="display: none;">
        <div class="settings-content">
            <h3 id="notesTitle"><script>document.write(t('browser_reader.notes_title'));</script></h3>
            <button class="settings-close" onclick="closeNotesPanel()">×</button>

            <div class="notes-tabs">
                <button class="tab-btn active" onclick="switchNotesTab('highlights')"><script>document.write(t('browser_reader.highlights_tab'));</script></button>
                <button class="tab-btn" onclick="switchNotesTab('bookmarks')"><script>document.write(t('browser_reader.bookmarks_tab'));</script></button>
                <button class="tab-btn" onclick="switchNotesTab('notes')"><script>document.write(t('common.memo'));</script></button>
            </div>

            <div class="notes-content" id="highlightsTab">
                <div class="notes-list" id="highlightsList"></div>
                <div class="notes-hint"><script>document.write(t('browser_reader.highlights_hint'));</script></div>
            </div>

            <div class="notes-content" id="bookmarksTab" style="display: none;">
                <div class="notes-list" id="bookmarksList"></div>
                <button onclick="addBookmark()" class="add-btn"><script>document.write(t('browser_reader.add_bookmark'));</script></button>
            </div>

            <div class="notes-content" id="notesTab" style="display: none;">
                <textarea id="noteInput" placeholder="{{t('browser_reader.note_placeholder')}}" rows="3"></textarea>
                <button onclick="addNote()" class="add-btn"><script>document.write(t('browser_reader.add_note'));</script></button>
                <div class="notes-list" id="notesList"></div>
            </div>
        </div>
    </div>

    <!-- 搜索框 -->
    <div class="search-container" id="searchContainer">
        <input type="text" id="searchInput" placeholder="{{t('browser_reader.search_placeholder')}}" onkeypress="handleSearchKeypress(event)">
        <button onclick="searchText()"><script>document.write(t('common.search'));</script></button>
        <button onclick="searchNext()"><script>document.write(t('browser_reader.search_next'));</script></button>
        <span class="search-count" id="searchCount"></span>
    </div>

    <!-- 目录切换按钮 -->
    <button class="toc-toggle-btn" onclick="toggleTOC()" title="{{t('common.toc')}}">☰</button>

    <!-- 书签按钮 -->
    <button class="bookmark-btn" id="bookmarkBtn" onclick="toggleBookmark()" title="{{t('common.bookmark')}}">🔖</button>

    <!-- 章节目录 -->
    <div class="toc-container" id="tocContainer">
        <div class="toc-header">
            <h3><script>document.write(t('common.chapter_toc'));</script></h3>
            <button class="toc-close" onclick="toggleTOC()">×</button>
        </div>
        <ul class="toc-list" id="tocList"></ul>
    </div>
    
    <!-- 自动滚动控制面板 -->
    <div class="auto-scroll-controls" id="autoScrollControls">
        <button onclick="decreaseScrollSpeed()">−</button>
        <span class="scroll-speed-display" id="scrollSpeedDisplay">1</span>
        <button onclick="increaseScrollSpeed()">+</button>
        <input type="range" id="scrollSpeedSlider" min="0.5" max="10" step="0.5" value="1" onchange="setScrollSpeed(this.value)">
        <button onclick="toggleAutoScroll()" id="autoScrollToggleBtn"><script>document.write(t('browser_reader.auto_scroll_start'));</script></button>
        <button onclick="resetAutoScroll()"><script>document.write(t('common.reset'));</script></button>
    </div>
    
    <!-- 朗读控制面板 -->
    <div class="speech-controls" id="speechControls">
        <button onclick="toggleSpeechPlayback()" id="speechPlaybackBtn"><script>document.write(t('browser_reader.speech_start'));</script></button>
        <select id="voiceSelect" onchange="changeVoice(this.value)">
            <option value=""><script>document.write(t('browser_reader.speech_select_voice'));</script></option>
        </select>
        <label><script>document.write(t('browser_reader.speech_speed'));</script> <input type="range" id="speechRate" min="0.5" max="2" step="0.1" value="1" onchange="changeSpeechRate(this.value)"></label>
        <label><script>document.write(t('browser_reader.speech_pitch'));</script> <input type="range" id="speechPitch" min="0.5" max="2" step="0.1" value="1" onchange="changeSpeechPitch(this.value)"></label>
        <span class="speech-status" id="speechStatus"><script>document.write(t('common.not_read'));</script></span>
    </div>
    
    <!-- 翻页容器 -->
    <div class="pagination-container" id="paginationContainer" style="display: none;">
        <div class="page-content" id="pageContent"></div>
    </div>
    
    <!-- 翻页控制按钮 -->
    <div class="pagination-controls" id="paginationControls" style="display: none;">
        <button onclick="previousPage()" id="prevPageBtn"><script>document.write(t('common.prev_page'));</script></button>
        <div class="page-info">
            <span id="currentPage">1</span> / <span id="totalPages">1</span>
        </div>
        <div class="page-jump">
            <input type="number" id="pageJumpInput" min="1" value="1" onchange="jumpToPage()">
            <button onclick="jumpToPage()"><script>document.write(t('common.jump'));</script></button>
        </div>
        <button onclick="nextPage()" id="nextPageBtn"><script>document.write(t('common.next_page'));</script></button>
    </div>
    
    <!-- 翻页设置面板 -->
    <div class="pagination-settings" id="paginationSettings">
        <div class="pagination-settings-content">
            <h3><script>document.write(t('common.page_settings'));</script></h3>
            <button class="pagination-settings-close" onclick="togglePaginationSettings()">×</button>
            
            <div class="setting-item">
                <label><script>document.write(t('browser_reader.page_effect'));</script></label>
                <select id="pageEffectSelect" onchange="changePageEffect(this.value)">
                    <option value="none"><script>document.write(t('browser_reader.effect_none'));</script></option>
                    <option value="slide"><script>document.write(t('browser_reader.effect_slide'));</script></option>
                    <option value="fade"><script>document.write(t('browser_reader.effect_fade'));</script></option>
                    <option value="flip"><script>document.write(t('browser_reader.effect_flip'));</script></option>
                    <option value="realistic"><script>document.write(t('browser_reader.effect_realistic'));</script></option>
                    <option value="book"><script>document.write(t('browser_reader.effect_book'));</script></option>
                </select>
            </div>
            
            <div class="setting-item">
                <label><script>document.write(t('browser_reader.auto_page_turn'));</script></label>
                <select id="autoPageTurnSelect" onchange="changeAutoPageTurn(this.value)">
                    <option value="off"><script>document.write(t('browser_reader.pagination_off'));</script></option>
                    <option value="10"><script>document.write(t('browser_reader.pagination_10s'));</script></option>
                    <option value="15"><script>document.write(t('browser_reader.pagination_15s'));</script></option>
                    <option value="30"><script>document.write(t('browser_reader.pagination_30s'));</script></option>
                    <option value="60"><script>document.write(t('browser_reader.pagination_60s'));</script></option>
                </select>
            </div>
            
            <div class="setting-actions">
                <button onclick="resetPaginationSettings()"><script>document.write(t('common.reset'));</script></button>
                <button onclick="togglePaginationSettings()"><script>document.write(t('common.close'));</script></button>
            </div>
        </div>
    </div>
    
    <!-- 进度同步设置面板 -->
    <div class="settings-panel" id="progressSyncPanel" style="display: none;">
        <div class="settings-content">
            <h3><script>document.write(t('common.progress_sync_settings'));</script></h3>
            <button class="settings-close" onclick="toggleProgressSync()">×</button>
            
            <div class="setting-item">
                <label><script>document.write(t('browser_reader.enable_progress_sync'));</script></label>
                <button class="toggle-btn" id="progressSyncToggle" onclick="toggleProgressSyncEnabled()"><script>document.write(t('common.enable'));</script></button>
            </div>
            
            <div class="setting-item">
                <label><script>document.write(t('browser_reader.sync_status'));</script></label>
                <span id="syncStatusText"><script>document.write(t('common.not_connected'));</script></span>
            </div>
            
            <div class="setting-item">
                <label>服务器地址</label>
                <span id="serverAddressText" style="font-family: monospace; font-size: 12px; color: #666;">检测中...</span>
            </div>
            
            <div class="setting-item">
                <label>连接模式</label>
                <span id="connectionModeText" style="color: #666;">检测中...</span>
            </div>
            
            <div class="setting-item">
                <label><script>document.write(t('browser_reader.last_sync_time'));</script></label>
                <span id="lastSyncTime"><script>document.write(t('browser_reader.never_synced'));</script></span>
            </div>
            
            <div class="setting-item">
                <label><script>document.write(t('browser_reader.auto_sync_interval'));</script></label>
                <select id="syncIntervalSelect" onchange="changeSyncInterval(this.value)">
                    <option value="300000"><script>document.write(t('browser_reader.sync_5min'));</script></option>
                    <option value="600000"><script>document.write(t('browser_reader.sync_10min'));</script></option>
                    <option value="1800000"><script>document.write(t('browser_reader.sync_30min'));</script></option>
                    <option value="3600000"><script>document.write(t('browser_reader.sync_1hour'));</script></option>
                    <option value="7200000"><script>document.write(t('browser_reader.sync_2hours'));</script></option>
                </select>
            </div>
            
            <div class="setting-actions">
                <button onclick="manualSync()"><script>document.write(t('browser_reader.sync_now'));</script></button>
                <button onclick="toggleProgressSync()"><script>document.write(t('common.close'));</script></button>
            </div>
        </div>
    </div>
    
    <!-- 文件导入面板 -->
    <div class="settings-panel" id="fileImportPanel" style="display: none;">
        <div class="settings-content">
            <h3><script>document.write(t('common.import_file'));</script></h3>
            <button class="settings-close" onclick="toggleFileImport()">×</button>
            
            <div class="setting-item">
                <label><script>document.write(t('browser_reader.drag_drop_file'));</script></label>
                <div id="dropZone" class="drop-zone">
                    <div class="drop-zone-content">
                        <div class="drop-icon">📁</div>
                        <p><script>document.write(t('common.drag_drop_here'));</script></p>
                        <p class="drop-hint"><script>document.write(t('common.or_click_select'));</script></p>
                        <input type="file" id="fileInput" accept=".txt,.html,.htm,.md,.pdf,.epub,.mobi,.azw,.azw3" onchange="handleFileSelect(event)">
                    </div>
                </div>
            </div>
            
            <div class="setting-item">
                <label><script>document.write(t('browser_reader.file_preview'));</script></label>
                <div id="filePreview" style="max-height: 200px; overflow-y: auto; border: 1px solid rgba(128, 128, 128, 0.3); padding: 10px; background: rgba(128, 128, 128, 0.05);">
                    <p style="color: #666;"><script>document.write(t('browser_reader.select_file_preview'));</script></p>
                </div>
            </div>
            
            <div class="setting-item">
                <label><script>document.write(t('browser_reader.file_title'));</script></label>
                <input type="text" id="fileTitle" placeholder="{{t('common.auto_from_filename')}}">
            </div>
            
            <div class="setting-actions">
                <button onclick="importFile()"><script>document.write(t('browser_reader.import_and_open'));</script></button>
                <button onclick="toggleFileImport()"><script>document.write(t('common.cancel'));</script></button>
            </div>
        </div>
    </div>
    
    <!-- 书库面板 -->
    <div class="settings-panel book-library-panel" id="bookLibraryPanel" style="display: none;">
        <div class="settings-content">
            <h3><script>document.write(t('common.my_bookshelf'));</script></h3>
            <button class="settings-close" onclick="toggleBookLibrary()">×</button>
            
            <div class="library-tabs">
                <button class="tab-btn active" data-tab="history" onclick="switchLibraryTab('history')"><script>document.write(t('browser_reader.reading_history'));</script></button>
                <button class="tab-btn" data-tab="imported" onclick="switchLibraryTab('imported')"><script>document.write(t('browser_reader.imported_books'));</script></button>
                <button class="tab-btn" data-tab="api" onclick="switchLibraryTab('api')">后端书库</button>
            </div>
            
            <!-- 阅读历史 -->
            <div class="library-content" id="historyTab">
                <div class="library-actions">
                    <div class="library-search">
                        <input type="text" id="librarySearchInput" placeholder="搜索书籍标题..." onkeyup="searchLibraryBooks()">
                        <button onclick="clearLibrarySearch()" id="clearSearchBtn" style="display: none;">×</button>
                    </div>
                    <button onclick="clearHistory()"><script>document.write(t('browser_reader.clear_history'));</script></button>
                    <button onclick="refreshHistory()"><script>document.write(t('common.refresh'));</script></button>
                </div>
                <div class="book-list" id="historyBookList">
                    <p style="color: #666; text-align: center; padding: 20px;"><script>document.write(t('common.no_read_history'));</script></p>
                </div>
                <div class="library-pager">
                    <button onclick="historyPrev()">上一页</button>
                    <span id="historyPageInfo">—</span>
                    <button onclick="historyNext()">下一页</button>
                </div>
            </div>
            
            <!-- 导入书籍 -->
            <div class="library-content" id="importedTab" style="display: none;">
                <div class="library-actions">
                    <div class="library-search">
                        <input type="text" id="importedSearchInput" placeholder="搜索书籍标题..." onkeyup="searchImportedBooks()">
                        <button onclick="clearImportedSearch()" id="clearImportedSearchBtn" style="display: none;">×</button>
                    </div>
                    <button onclick="addBookFromLibrary()"><script>document.write(t('common.add_book'));</script></button>
                    <button onclick="showAddDirectoryModal()"><script>document.write(t('common.add_dir'));</script></button>
                    <button onclick="exportLibrary()"><script>document.write(t('browser_reader.export_library'));</script></button>
                    <button onclick="showStorageInfo()" title="存储使用情况">📊</button>
                    <button onclick="clearAllImportedBooks()" style="background-color: #ff6b6b;" title="清空所有导入书籍"><script>document.write(t('browser_reader.clear_all_books'));</script></button>
                </div>
                <div class="book-list" id="importedBookList">
                    <p style="color: #666; text-align: center; padding: 20px;"><script>document.write(t('browser_reader.no_imported_books'));</script></p>
                </div>
                <div class="library-pager">
                    <button onclick="importedPrev()">上一页</button>
                    <span id="importedPageInfo">—</span>
                    <button onclick="importedNext()">下一页</button>
                </div>
            </div>
            <!-- 后端书库 -->
            <div class="library-content" id="apiTab" style="display: none;">
                <div class="library-actions">
                    <div class="library-search">
                        <input type="text" id="apiSearchInput" placeholder="搜索书库..." onkeyup="searchApiBooks()">
                        <button onclick="clearApiSearch()" id="clearApiSearchBtn" style="display: none;">×</button>
                    </div>
                    <select id="apiSortSelect" onchange="apiPage=1;loadApiBooks()" style="max-width: 160px;">
                        <option value="add_date desc">添加时间 ↓</option>
                        <option value="title asc">书名 ↑</option>
                        <option value="title desc">书名 ↓</option>
                        <option value="author asc">作者 ↑</option>
                        <option value="file_size desc">大小 ↓</option>
                    </select>
                    <select id="apiCategoryFilter" multiple size="3" style="min-width:150px;" title="题材分类（可多选，Ctrl/Cmd 可多选）" onchange="apiPage=1;loadApiBooks()"></select>
                    <button onclick="openApiFilter()">筛选</button>
                    <button onclick="loadApiBooks()">刷新</button>
                </div>
                <div class="book-list" id="apiBookList">
                    <p style="color: #666; text-align: center; padding: 20px;">加载中…</p>
                </div>
                <div class="library-pager">
                    <button onclick="apiPrev()">上一页</button>
                    <span id="apiPageInfo">—</span>
                    <button onclick="apiNext()">下一页</button>
                </div>
                <div id="apiFilterModal" style="position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,.45);display:none;z-index:10000;align-items:center;justify-content:center;">
                    <div style="background:#fff;color:#222;width:min(520px,92vw);max-height:88vh;overflow:auto;padding:18px;border-radius:10px;box-shadow:0 8px 32px rgba(0,0,0,.25);">
                        <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:12px;">
                            <h3 style="margin:0;">书库筛选</h3>
                            <button onclick="closeApiFilter()" style="border:none;background:none;font-size:20px;">×</button>
                        </div>
                        <p style="font-size:12px;color:#666;margin:0 0 10px;">分类可多选（命中任一）；其他条件并行组合；留空表示不限制</p>
                        <label style="display:block;font-weight:600;margin:10px 0 4px;">题材分类（可多选）</label>
                        <select id="apiFilterCategories" multiple size="6" style="width:100%;"></select>
                        <label style="display:block;font-weight:600;margin:10px 0 4px;">作者</label>
                        <div><label><input type="radio" name="apiAuthor" value="any" checked> 不限</label> <label><input type="radio" name="apiAuthor" value="no"> 无作者</label> <label><input type="radio" name="apiAuthor" value="has"> 有作者</label></div>
                        <label style="display:block;font-weight:600;margin:10px 0 4px;">标签</label>
                        <div><label><input type="radio" name="apiTags" value="any" checked> 不限</label> <label><input type="radio" name="apiTags" value="no"> 无标签</label> <label><input type="radio" name="apiTags" value="has"> 有标签</label></div>
                        <label style="display:block;font-weight:600;margin:10px 0 4px;">文件情况</label>
                        <div><label><input type="radio" name="apiFile" value="any" checked> 不限</label> <label><input type="radio" name="apiFile" value="no"> 无文件</label> <label><input type="radio" name="apiFile" value="has"> 有文件</label></div>
                        <label style="display:block;font-weight:600;margin:10px 0 4px;">拼音</label>
                        <div><label><input type="radio" name="apiPinyin" value="any" checked> 不限</label> <label><input type="radio" name="apiPinyin" value="no"> 无拼音</label> <label><input type="radio" name="apiPinyin" value="has"> 有拼音</label></div>
                        <label style="display:block;font-weight:600;margin:10px 0 4px;">文件大小（MB）</label>
                        <div style="display:flex;gap:8px;"><input type="number" id="apiFilterSizeMin" placeholder="最小值" style="flex:1;"><input type="number" id="apiFilterSizeMax" placeholder="最大值" style="flex:1;"></div>
                        <label style="display:block;font-weight:600;margin:10px 0 4px;">入库时间</label>
                        <div style="display:flex;gap:8px;"><input type="date" id="apiFilterAfter" style="flex:1;"><input type="date" id="apiFilterBefore" style="flex:1;"></div>
                        <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:16px;">
                            <button onclick="resetApiFilter()">重置</button>
                            <button onclick="closeApiFilter()">取消</button>
                            <button onclick="applyApiFilter()" style="background:#4c8bf5;color:#fff;border:none;padding:6px 16px;border-radius:4px;">应用</button>
                        </div>
                    </div>
                </div>
            </div>
        </div>
    </div>
    
    <!-- 添加目录弹窗 -->
    <div class="settings-panel" id="addDirectoryModal" style="display: none;">
        <div class="settings-content">
            <h3><script>document.write(t('common.add_dir'));</script></h3>
            <button class="settings-close" onclick="closeAddDirectoryModal()">×</button>
            
            <div class="setting-item">
                <label><script>document.write(t('common.select_dir'));</script></label>
                <div id="directoryDropZone" class="drop-zone">
                    <div class="drop-zone-content">
                        <div class="drop-icon">📁</div>
                        <p><script>document.write(t('browser_reader.select_directory_hint'));</script></p>
                        <p class="drop-hint"><script>document.write(t('browser_reader.or_click_select_directory'));</script></p>
                        <input type="file" id="directoryInput" webkitdirectory directory multiple style="display: none;" onchange="handleDirectorySelect(event)">
                    </div>
                </div>
            </div>
            
            <div class="setting-item">
                <label><script>document.write(t('browser_reader.selected_directory'));</script></label>
                <input type="text" id="directoryPath" placeholder="{{t('common.no_dir_selected')}}" readonly style="background: rgba(128, 128, 128, 0.1);">
            </div>
            
            <div class="setting-item">
                <label><script>document.write(t('browser_reader.recursive_scan'));</script></label>
                <input type="checkbox" id="recursiveScan" checked>
            </div>
            
            <div class="setting-actions">
                <button onclick="confirmAddDirectory()"><script>document.write(t('browser_reader.confirm_add_directory'));</script></button>
                <button onclick="closeAddDirectoryModal()"><script>document.write(t('common.cancel'));</script></button>
            </div>
        </div>
    </div>
    
    <!-- 内容区域 -->
    <div class="content" id="content">
        {content}
    </div>
    
    <script>
        // 语言包支持 - translations 与 t() 已提前到 <head> 定义（避免解析期 TDZ 导致内联 document.write 失败）
        
        // 替换所有翻译占位符
        function replaceAllPlaceholders() {{
            // 替换所有包含翻译占位符的文本节点
            const walker = document.createTreeWalker(
                document.body,
                NodeFilter.SHOW_TEXT,
                null,
                false
            );
            
            const textNodes = [];
            let node;
            while (node = walker.nextNode()) {{
                if (node.textContent.includes('{{t(') && node.textContent.includes(')}}')) {{
                    textNodes.push(node);
                }}
            }}
            
            textNodes.forEach(textNode => {{
                const text = textNode.textContent;
                const newText = text.replace(/{{t\('([^']+)'\)}}/g, function(match, key) {{
                    const value = key.split('.').reduce((obj, k) => obj && obj[k], translations);
                    return value || match;
                        }});
                textNode.textContent = newText;
            }});

            // 替换所有元素的placeholder属性中的翻译占位符
            const allElements = document.querySelectorAll('*');
            allElements.forEach(element => {{
                const placeholder = element.getAttribute('placeholder');
                if (placeholder && placeholder.includes('{{t(')) {{
                    const newPlaceholder = placeholder.replace(/{{t\('([^']+)'\)}}/g, function(match, key) {{
                        const value = key.split('.').reduce((obj, k) => obj && obj[k], translations);
                        return value || match;
                    }});
                    element.setAttribute('placeholder', newPlaceholder);
                }}
                
                const title = element.getAttribute('title');
                if (title && title.includes('{{t(')) {{
                    const newTitle = title.replace(/{{t\('([^']+)'\)}}/g, function(match, key) {{
                        const value = key.split('.').reduce((obj, k) => obj && obj[k], translations);
                        return value || match;
                    }});
                    element.setAttribute('title', newTitle);
                }}
            }});
        }}
        
        // 翻译函数
        function t(key, params = {{}}) {{
            let value = key.split('.').reduce((obj, k) => obj && obj[k], translations);
            if (!value) return key;
            
            // 替换参数
            for (const [param, val] of Object.entries(params)) {{
                value = value.replace(new RegExp(`{{${{param}}}}`, 'g'), val);
            }}
            return value;
        }}
        
        // 页面加载完成后替换翻译占位符
        document.addEventListener('DOMContentLoaded', function() {{
            replaceAllPlaceholders();
            
            // 确保进度同步UI正确初始化
            updateProgressSyncUI();
        }});
        
        {BrowserReader.get_permission_script()}
        
        // 当前设置
        let currentSettings = {str(settings)};
        
        
        
        // 全局主题变量
        const themes = {str(BrowserReader.THEMES)};
        
        // 翻页功能变量
        let isPaginationMode = false;
        let currentPageIndex = 0;
        let pages = [];
        let pageEffect = 'none';
        let autoPageTurnTimer = null;
        let autoPageTurnInterval = 0;

        // 自动保存进度定时器
        let saveProgressTimer = null;
        let saveProgressInterval = 7200000; // 2 小时保存一次

        // 标记:页面加载后短时间内禁用自动保存,避免恢复进度时触发错误保存
        let isPageLoading = true;
        let pageLoadStartTime = Date.now();
        const pageLoadCooldown = 3000; // 页面加载冷却时间3秒

        // 缓存上一次保存的进度值
        let cachedProgress = null;
        let cachedScrollTop = 0;
        let cachedScrollHeight = 0;
        
        // 进度API地址 - 使用let而不是const，以便可以动态更新
        let SAVE_PROGRESS_URL = {f'"{save_progress_url}"' if save_progress_url else 'null'};
        let LOAD_PROGRESS_URL = {f'"{load_progress_url}"' if load_progress_url else 'null'};
        
        // 后端接口密钥：所有数据传输接口需携带此密钥（开放模式为空则不使用）
        let READER_SECRET = {f'"{api_secret}"' if api_secret else '""'};

        // 局域网阅读页才提供 TXT 下载（file:// 离线版无 /download_book 服务）
        const LAN_DOWNLOAD_ENABLED = {download_txt_js};
        window.__BR_LAN_DOWNLOAD__ = LAN_DOWNLOAD_ENABLED;
        
        // 当前实例标识：只有返回该标识的服务才是"我这个实例"的后端（多实例隔离）
        let READER_INSTANCE_ID = {f'"{_get_reader_instance_id()}"'};
        // 当前信任的后端实例标识（初始为本实例；故障转移采纳新后端后随之更新）
        let CURRENT_BACKEND_INSTANCE = READER_INSTANCE_ID;
        // 故障转移扫描的起始端口（配置的基础端口；本实例实际端口可能已顺延）
        let READER_BASE_PORT = {browser_server_base_port};
        // 扫描范围与次数限制：全部来自设置中心（browser_server.port_range_min/max、max_retry_attempts），
        // 与后端选端口的规则保持一致，避免无限制扫描占用资源
        let READER_PORT_RANGE_MIN = {_port_range_min};
        let READER_PORT_RANGE_MAX = {_port_range_max};
        let READER_MAX_RETRY = {_max_retry};
        // 扫描状态：游标跨轮续扫 + 失败轮次上限（达到上限后停止自动扫描，刷新页面才会重置）
        const failoverState = {{ cursor: null, failedRounds: 0, nextScanAt: 0 }};
        
        // 暴露到window对象，以便可以动态更新
        window.SAVE_PROGRESS_URL = SAVE_PROGRESS_URL;
        window.LOAD_PROGRESS_URL = LOAD_PROGRESS_URL;
        window.READER_SECRET = READER_SECRET;
        
        // 调试：输出URL设置情况
        console.log('=== 浏览器阅读器初始化 ===');
        console.log('SAVE_PROGRESS_URL:', SAVE_PROGRESS_URL);
        console.log('LOAD_PROGRESS_URL:', LOAD_PROGRESS_URL);
        console.log('Python传入的save_progress_url:', {f'"{save_progress_url}"' if save_progress_url else 'null'});
        console.log('Python传入的load_progress_url:', {f'"{load_progress_url}"' if load_progress_url else 'null'});

        // 后端在线状态
        let isBackendOnline = SAVE_PROGRESS_URL ? true : false;
        
        // 进度同步设置
        let progressSyncEnabled = (localStorage.getItem('progressSyncEnabled') !== null) ? (localStorage.getItem('progressSyncEnabled') === 'true') : {_progress_sync_default};
        let syncInterval = parseInt(localStorage.getItem('syncInterval') || '7200000'); // 默认2小时
        let lastSyncTime = localStorage.getItem('lastSyncTime') || null;
        
        // 书籍ID（用于区分不同书籍的本地进度/标注存储）
        let BOOK_ID = '{book_id or title}';
        // P6.11：后端进度回调统一按书籍公开标识注册，上报必须用同一个键；
        // 本地 localStorage 键仍用 BOOK_ID，避免既有本地进度/标注失效。
        const PROGRESS_BOOK_KEY = window.__BR_BOOK_KEY__ || BOOK_ID;
        
        // 书籍文件路径（用于「查看文件」功能）
        const BOOK_FILE_PATH = {file_path_js};
        
        // 初始进度（从Python端传递）
        const INITIAL_PROGRESS = {initial_progress if initial_progress is not None else 'null'};
        // P6.6：服务端进度写入时间（毫秒）；缺省 0 表示没有可靠时间戳，此时以弹窗代替静默覆盖
        const INITIAL_PROGRESS_TS = {initial_progress_ts if initial_progress_ts is not None else '0'};
        
        // 获取书籍特定的本地进度键名
        function getLocalProgressKey(bookId = BOOK_ID) {{
            return 'localReadingProgress_' + bookId;
        }}
        
        // 获取书籍特定的本地进度数据
        function getLocalProgressData(bookId = BOOK_ID) {{
            const key = getLocalProgressKey(bookId);
            const data = localStorage.getItem(key);
            return data ? JSON.parse(data) : null;
        }}
        
        // 保存书籍特定的本地进度数据
        function setLocalProgressData(data, bookId = BOOK_ID) {{
            const key = getLocalProgressKey(bookId);
            localStorage.setItem(key, JSON.stringify(data));
            console.log('进度已保存到本地存储 [' + bookId + ']');
        }}
        
        // 更新当前书籍ID并重新加载进度
        function updateCurrentBook(newBookId) {{
            if (newBookId !== BOOK_ID) {{
                console.log('切换书籍：从 [' + BOOK_ID + '] 到 [' + newBookId + ']');
                
                // 保存当前书籍的进度（如果有的话）
                const currentScrollTop = window.scrollY;
                const currentScrollHeight = document.documentElement.scrollHeight || document.body.scrollHeight;
                const currentClientHeight = window.innerHeight;
                const currentProgress = currentScrollHeight > currentClientHeight ? 
                    (currentScrollTop / (currentScrollHeight - currentClientHeight)) * 100 : 0;
                
                if (currentProgress > 0) {{
                    const currentData = {{
                        progress: (currentProgress / 100).toFixed(15),
                        scrollTop: currentScrollTop,
                        scrollHeight: currentScrollHeight,
                        current_page: Math.floor(currentProgress / 100 * 100),
                        total_pages: 100,
                        word_count: 0,
                        timestamp: Date.now()
                    }};
                    setLocalProgressData(currentData, BOOK_ID);
                    console.log('已保存书籍 [' + BOOK_ID + '] 的当前进度: ' + currentProgress.toFixed(2) + '%');
                }}
                
                // 更新书籍ID
                BOOK_ID = newBookId;
                console.log('当前书籍ID已更新为: [' + BOOK_ID + ']');
                
                // 重新加载新书籍的进度
                loadBookProgress();
            }}
        }}
        
        // 加载当前书籍的进度
        function loadBookProgress() {{
            console.log('开始加载当前书籍的进度 [书籍ID:', BOOK_ID + ']');
            
            // 确保DOM已经完全渲染后再加载进度
            if (document.readyState === 'loading') {{
                console.log('文档还在加载中，等待DOMContentLoaded事件');
                document.addEventListener('DOMContentLoaded', () => {{
                    setTimeout(() => loadBookProgressInternal(), 100);
                }});
                return;
            }}
            
            loadBookProgressInternal();
        }}
        
        function loadBookProgressInternal() {{
            console.log('加载进度内部逻辑 [书籍ID:', BOOK_ID + ']');
            
            // 优先使用Python端传递的初始进度（仅在首次加载时）
            if (INITIAL_PROGRESS !== null && INITIAL_PROGRESS > 0 && !window.hasLoadedInitialProgress) {{
                console.log('处理Python端传递的初始进度:', (INITIAL_PROGRESS * 100).toFixed(2) + '%');
                
                const initialData = {{
                    progress: INITIAL_PROGRESS.toFixed(15),
                    scrollTop: 0,
                    scrollHeight: document.documentElement.scrollHeight || 10000,
                    current_page: Math.floor(INITIAL_PROGRESS * 100),
                    total_pages: 100,
                    word_count: 0,
                    timestamp: INITIAL_PROGRESS_TS,
                    updated_at: INITIAL_PROGRESS_TS,
                    isInitial: true
                }};
                // P6.6：本地进度比服务端更新时弹窗询问，默认不静默覆盖
                let localData = null;
                try {{ localData = getLocalProgressData(); }} catch (e) {{ localData = null; }}
                const conflictChoice = window.BRSyncQueue
                    ? window.BRSyncQueue.resolveProgressConflict(initialData, localData)
                    : Promise.resolve('server');
                window.hasLoadedInitialProgress = true;
                conflictChoice.then(choice => {{
                    if (choice === 'local' && localData) {{
                        console.log('冲突解决：使用本地进度');
                        const localProgress = parseFloat(localData.progress) || 0;
                        applyServerProgress(localData, localProgress, localProgress * 100);
                    }} else {{
                        console.log('冲突解决：使用服务端进度');
                        applyServerProgress(initialData, INITIAL_PROGRESS, INITIAL_PROGRESS * 100);
                        setLocalProgressData(initialData);
                    }}
                }});
                return;
            }}
            
            // 尝试加载本地进度
            loadLocalProgress();
        }}
        
        
        
        // 文件导入相关
        let selectedFile = null;
        let fileContent = null;
        let selectedDirectoryFiles = null; // 存储选择的目录文件列表
        
        // 书库相关
        let readingHistory = JSON.parse(localStorage.getItem('readingHistory') || '[]');
        let importedBooks = JSON.parse(localStorage.getItem('importedBooks') || '[]');

        // IndexedDB 数据库配置
        const DB_NAME = 'BookReaderDB';
        const DB_VERSION = 1;
        const BOOK_CONTENT_STORE = 'bookContents';

        // IndexedDB 工具函数
        const IndexedDBUtils = {{
            // 打开数据库
            openDB: function() {{
                return new Promise((resolve, reject) => {{
                    const request = indexedDB.open(DB_NAME, DB_VERSION);

                    request.onerror = function(event) {{
                        console.error('IndexedDB 打开失败:', event);
                        reject(event.target.error);
                    }};

                    request.onsuccess = function(event) {{
                        resolve(event.target.result);
                    }};

                    request.onupgradeneeded = function(event) {{
                        const db = event.target.result;
                        if (!db.objectStoreNames.contains(BOOK_CONTENT_STORE)) {{
                            db.createObjectStore(BOOK_CONTENT_STORE, {{ keyPath: 'bookId' }});
                            console.log('IndexedDB 对象存储创建成功');
                        }}
                    }};
                }});
            }},

            // 保存书籍内容到 IndexedDB
            saveBookContent: async function(bookId, content, retryCount = 0) {{
                try {{
                    const db = await this.openDB();
                    const transaction = db.transaction([BOOK_CONTENT_STORE], 'readwrite');
                    const store = transaction.objectStore(BOOK_CONTENT_STORE);

                    const request = store.put({{ bookId: bookId, content: content }});

                    return new Promise((resolve, reject) => {{
                        // 设置超时机制 - Safari 需要更长的超时时间
                        const timeout = setTimeout(() => {{
                            console.warn('IndexedDB 保存超时:', bookId);
                            reject(new Error('保存超时'));
                        }}, 30000); // 增加到 30 秒超时

                        request.onsuccess = function() {{
                            clearTimeout(timeout);
                            console.log('书籍内容已保存到 IndexedDB:', bookId);
                            resolve(true);
                        }};
                        request.onerror = function() {{
                            clearTimeout(timeout);
                            console.error('保存书籍内容到 IndexedDB 失败:', request.error);
                            reject(request.error);
                        }};
                    }});
                }} catch (error) {{
                    console.error('IndexedDB 保存失败:', error);
                    throw error;
                }}
            }},

            // 带重试机制的保存书籍内容
            saveBookContentWithRetry: async function(bookId, content, maxRetries = 3) {{
                for (let i = 0; i < maxRetries; i++) {{
                    try {{
                        await this.saveBookContent(bookId, content);
                        return true;
                    }} catch (error) {{
                        console.error(`保存书籍内容失败 (尝试 ${{i + 1}}/${{maxRetries}}):`, error);
                        if (i < maxRetries - 1) {{
                            // 指数退避重试
                            const delay = Math.pow(2, i) * 1000;
                            console.log(`等待 ${{delay}}ms 后重试...`);
                            await new Promise(resolve => setTimeout(resolve, delay));
                        }} else {{
                            throw error;
                        }}
                    }}
                }}
            }},

            // 保存队列 - 用于批量保存，避免并发过多导致 Safari 崩溃或超时
            saveQueue: [],
            isProcessing: false,

            // 添加到保存队列
            addToQueue: async function(bookId, content) {{
                return new Promise((resolve, reject) => {{
                    this.saveQueue.push({{
                        bookId,
                        content,
                        resolve,
                        reject
                    }});
                    this.processQueue();
                }});
            }},

            // 处理保存队列
            processQueue: async function() {{
                if (this.isProcessing || this.saveQueue.length === 0) {{
                    return;
                }}

                this.isProcessing = true;
                console.log(`开始处理保存队列，队列长度: ${{this.saveQueue.length}}`);

                while (this.saveQueue.length > 0) {{
                    const item = this.saveQueue.shift();
                    try {{
                        await this.saveBookContentWithRetry(item.bookId, item.content);
                        item.resolve(true);
                    }} catch (error) {{
                        console.error(`队列保存失败:`, item.bookId, error);
                        item.reject(error);
                    }}
                    // 添加小延迟，避免 Safari 压力过大
                    if (this.saveQueue.length > 0) {{
                        await new Promise(resolve => setTimeout(resolve, 100));
                    }}
                }}

                this.isProcessing = false;
                console.log('保存队列处理完成');
            }},

            // 从 IndexedDB 获取书籍内容
            getBookContent: async function(bookId) {{
                try {{
                    const db = await this.openDB();
                    const transaction = db.transaction([BOOK_CONTENT_STORE], 'readonly');
                    const store = transaction.objectStore(BOOK_CONTENT_STORE);
                    const request = store.get(bookId);

                    return new Promise((resolve, reject) => {{
                        // 设置超时机制 - Safari 需要更长的超时时间
                        const timeout = setTimeout(() => {{
                            console.warn('IndexedDB 读取超时:', bookId);
                            resolve(null);
                        }}, 30000); // 增加到 30 秒超时

                        request.onsuccess = function() {{
                            clearTimeout(timeout);
                            const result = request.result;
                            if (result) {{
                                console.log('从 IndexedDB 获取书籍内容成功:', bookId);
                                resolve(result.content);
                            }} else {{
                                console.log('IndexedDB 中未找到书籍内容:', bookId);
                                resolve(null);
                            }}
                        }};
                        request.onerror = function() {{
                            clearTimeout(timeout);
                            console.error('从 IndexedDB 获取书籍内容失败:', request.error);
                            reject(request.error);
                        }};
                    }});
                }} catch (error) {{
                    console.error('IndexedDB 读取失败:', error);
                    return null;
                }}
            }},

            // 删除书籍内容
            deleteBookContent: async function(bookId) {{
                try {{
                    const db = await this.openDB();
                    const transaction = db.transaction([BOOK_CONTENT_STORE], 'readwrite');
                    const store = transaction.objectStore(BOOK_CONTENT_STORE);
                    const request = store.delete(bookId);

                    return new Promise((resolve, reject) => {{
                        request.onsuccess = function() {{
                            console.log('书籍内容已从 IndexedDB 删除:', bookId);
                            resolve(true);
                        }};
                        request.onerror = function() {{
                            console.error('从 IndexedDB 删除书籍内容失败:', request.error);
                            reject(request.error);
                        }};
                    }});
                }} catch (error) {{
                    console.error('IndexedDB 删除失败:', error);
                    throw error;
                }}
            }},

            // 获取队列长度
            getQueueLength: function() {{
                return this.saveQueue.length;
            }},

            // 获取所有书籍内容的 ID
            getAllBookIds: async function() {{
                try {{
                    const db = await this.openDB();
                    const transaction = db.transaction([BOOK_CONTENT_STORE], 'readonly');
                    const store = transaction.objectStore(BOOK_CONTENT_STORE);
                    const request = store.getAllKeys();

                    return new Promise((resolve, reject) => {{
                        request.onsuccess = function() {{
                            resolve(request.result);
                        }};
                        request.onerror = function() {{
                            console.error('获取书籍 ID 列表失败:', request.error);
                            reject(request.error);
                        }};
                    }});
                }} catch (error) {{
                    console.error('获取书籍 ID 列表失败:', error);
                    return [];
                }}
            }}
        }};

        // 数据迁移：将旧版本 localStorage 中的书籍内容迁移到 IndexedDB
        (async function migrateOldData() {{
            try {{
                // 检查是否已迁移过
                if (localStorage.getItem('dataMigratedToIndexedDB') === 'true') {{
                    return;
                }}
                
                // 检查是否有旧数据需要迁移（书籍对象中包含 content 字段）
                const hasOldContent = importedBooks.some(book => book.content && typeof book.content === 'string');
                if (!hasOldContent) {{
                    localStorage.setItem('dataMigratedToIndexedDB', 'true');
                    return;
                }}
                
                console.log('开始迁移旧数据到 IndexedDB...');
                
                // 迁移每本书的内容到 IndexedDB
                for (const book of importedBooks) {{
                    if (book.content && typeof book.content === 'string') {{
                        try {{
                            await IndexedDBUtils.saveBookContentWithRetry(book.id, book.content);
                            // 移除本地存储中的 content，只保留元数据
                            book.content = undefined;
                            book.isLoaded = true;
                        }} catch (e) {{
                            console.error('迁移书籍失败:', book.id, e);
                        }}
                    }}
                }}
                
                // 保存迁移后的元数据
                await saveImportedBooksToStorage();
                localStorage.setItem('dataMigratedToIndexedDB', 'true');
                console.log('旧数据迁移完成');
                
            }} catch (error) {{
                console.error('数据迁移失败:', error);
            }}
        }})();

        // LocalStorage存储管理（只存储元数据，内容存储在 IndexedDB）
        async function saveImportedBooksToStorage() {{
            try {{
                // 只保存书籍元数据（不含 content），content 存储在 IndexedDB 中
                const booksMetadata = importedBooks.map(book => ({{
                    id: book.id,
                    title: book.title,
                    fileName: book.fileName,
                    importTime: book.importTime,
                    filePath: book.filePath,
                    lastReadTime: book.lastReadTime,
                    isLoaded: book.isLoaded
                }}));
                localStorage.setItem('importedBooks', JSON.stringify(booksMetadata));
                return true;
            }} catch (error) {{
                console.error('保存导入书籍到LocalStorage失败:', error);
                if (error.name === 'QuotaExceededError') {{
                    showNotification('存储空间已满，正在清理数据...');
                    // 清理所有导入书籍
                    try {{
                        localStorage.removeItem('importedBooks');
                        importedBooks = [];
                        showNotification('已清理所有导入书籍，请重新导入');
                    }} catch (clearError) {{
                        showNotification('清理数据失败，请检查浏览器设置');
                    }}
                }} else {{
                    showNotification('保存数据失败: ' + error.message);
                }}
                return false;
            }}
        }}
        

        // 判断健康检查的响应是否来自"当前信任的后端"。
        // 初始只认本实例；故障转移采纳其它实例后，信任实例随之更新。
        async function isOwnServerResponse(response) {{
            if (!response || !response.ok) return false;
            try {{
                const data = await response.clone().json();
                if (data && data.instance && CURRENT_BACKEND_INSTANCE && data.instance !== CURRENT_BACKEND_INSTANCE) {{
                    console.warn('忽略其它阅读器实例的服务:', data.instance);
                    return false;
                }}
            }} catch (e) {{
                // 老版本服务没有 instance 字段，按兼容处理
            }}
            return true;
        }}

        // 检测后端是否在线
        async function checkBackendStatus() {{
            if (!SAVE_PROGRESS_URL && !LOAD_PROGRESS_URL) {{
                // 页面生成时本实例服务尚未就绪（URL 为空）；
                // 按本实例注入的 host/port 探测一次，且必须是本实例的服务才回填
                try {{
                    const base = 'http://{browser_server_host}:{browser_server_port}';
                    const resp = await Promise.race([
                        fetch(base + '/health_check', {{ method: 'GET', cache: 'no-cache' }}),
                        new Promise((_, reject) => setTimeout(() => reject(new Error('Timeout')), 3000))
                    ]);
                    if (await isOwnServerResponse(resp)) {{
                        SAVE_PROGRESS_URL = base + '/save_progress';
                        LOAD_PROGRESS_URL = base + '/load_progress';
                        window.SAVE_PROGRESS_URL = SAVE_PROGRESS_URL;
                        window.LOAD_PROGRESS_URL = LOAD_PROGRESS_URL;
                        isBackendOnline = true;
                        updateServerConnectionInfo();
                        updateBackendStatusDisplay();
                        return true;
                    }}
                }} catch (e) {{
                    console.log('按配置地址探测后端失败:', e);
                }}
                isBackendOnline = false;
                return false;
            }}

            try {{
                let checkUrl = SAVE_PROGRESS_URL || LOAD_PROGRESS_URL;
                
                // 创建带超时的Promise
                const fetchWithTimeout = (url, options, timeout = 3000) => {{
                    return Promise.race([
                        fetch(url, options),
                        new Promise((_, reject) =>
                            setTimeout(() => reject(new Error('Timeout')), timeout)
                        )
                    ]);
                }};
                
                // 首选当前后端地址
                try {{
                    const healthCheckUrl = checkUrl.replace(new RegExp("save_progress|load_progress"), "health_check");
                    console.log('尝试健康检查URL:', healthCheckUrl);
                    const response = await fetchWithTimeout(healthCheckUrl, {{
                        method: 'GET',
                        cache: 'no-cache'
                    }});

                    if (await isOwnServerResponse(response)) {{
                        isBackendOnline = true;
                        updateServerConnectionInfo();
                        updateBackendStatusDisplay();
                        return true;
                    }}
                    console.log('当前后端不可用，尝试故障转移扫描其它端口');
                }} catch (e) {{
                    console.log('健康检查失败，尝试故障转移扫描其它端口:', e);
                }}

                // 故障转移：当前后端已关闭时，扫描其它端口寻找仍在运行的阅读器实例。
                // 总轮数与频率双重限制：最多 READER_MAX_RETRY 轮失败后停止自动扫描；
                // 相邻轮之间指数退避（30s 起步，最长 10 分钟），避免无限扫描占用资源。
                const _now = Date.now();
                if (failoverState.failedRounds >= READER_MAX_RETRY) {{
                    console.warn('故障转移扫描已达上限(' + READER_MAX_RETRY + ' 轮)，停止自动扫描；刷新页面可重置');
                }} else if (_now < failoverState.nextScanAt) {{
                    console.log('故障转移扫描退避中，本轮跳过');
                }} else {{
                    try {{
                        const found = await discoverServer();
                        if (found) {{
                            const base = 'http://' + found.host + ':' + found.port;
                            console.log('故障转移: 发现可用后端', base, '实例:', found.instance || '未知');
                            SAVE_PROGRESS_URL = base + '/save_progress';
                            LOAD_PROGRESS_URL = base + '/load_progress';
                            window.SAVE_PROGRESS_URL = SAVE_PROGRESS_URL;
                            window.LOAD_PROGRESS_URL = LOAD_PROGRESS_URL;
                            // 信任实例更新为被采纳的后端，后续健康检查以它为准
                            CURRENT_BACKEND_INSTANCE = found.instance || '';
                            // 数据接口（同步面板）跟随切换；显式配置的远程后端地址不覆盖
                            try {{
                                const oldBase = window.__BR_API_BASE__ || '';
                                if (!oldBase || /localhost|127\.0\.0\.1/.test(oldBase)) {{
                                    window.__BR_API_BASE__ = base;
                                }}
                            }} catch (e) {{}}
                            if (typeof showNotification === 'function') {{
                                showNotification('原后端不可达，已切换到后端 ' + found.host + ':' + found.port);
                            }}
                            isBackendOnline = true;
                            updateServerConnectionInfo();
                            updateBackendStatusDisplay();
                            return true;
                        }}
                        // 本轮未找到：安排退避
                        failoverState.nextScanAt = Date.now() + Math.min(30000 * Math.pow(2, failoverState.failedRounds), 600000);
                        console.log('故障转移第', failoverState.failedRounds, '轮未找到可用后端，下次扫描将退避');
                    }} catch (e) {{
                        console.log('故障转移扫描失败:', e);
                    }}
                }}

                isBackendOnline = false;
                updateServerConnectionInfo();
                updateBackendStatusDisplay();
                return false;
            }} catch (error) {{
                console.log(t('browser_reader.backend_check_failed'), error);
                isBackendOnline = false;
                updateServerConnectionInfo();
                return false;
            }}
        }}
        
        // 故障转移：当前后端不可达时，按设置中心的端口范围扫描其它实例。
        // 规则与后端选端口一致：实例顺延只落在 基础端口..基础端口+100 且不超出 port_range_max，
        // 因此扫描窗口 = [max(基础端口, port_range_min), min(基础端口+100, port_range_max)]；
        // 每轮最多探测 READER_MAX_RETRY（max_retry_attempts）个端口，游标跨轮续扫，
        // 窗口扫完仍未找到计一轮失败（由调用方限制总轮数并退避）。
        async function discoverServer() {{
            const host = '{browser_server_host}';
            const lo = Math.max(READER_BASE_PORT || {browser_server_port}, READER_PORT_RANGE_MIN);
            let hi = Math.min(lo + 100, READER_PORT_RANGE_MAX);
            if (hi < lo) {{
                // 基础端口与设置中心范围脱节（如手动指定了范围外的端口）：
                // 退化为从基础端口起限量扫描，保证故障转移仍可用
                hi = lo + READER_MAX_RETRY - 1;
            }}
            const currentPort = getCurrentPort();
            if (failoverState.cursor === null) failoverState.cursor = lo;
            for (let tried = 0; tried < READER_MAX_RETRY && failoverState.cursor <= hi;) {{
                const port = failoverState.cursor++;
                if (port === currentPort) continue; // 当前地址已确认失败，跳过
                tried++;
                try {{
                    // 每个端口的探测都必须有超时：后端离线时原本会串行等待上百个
                    // 无响应的连接，阻塞保存进度等主线程流程。
                    const controller = new AbortController();
                    const timeoutId = setTimeout(() => controller.abort(), 2000);
                    let response;
                    try {{
                        response = await fetch("http://" + host + ":" + port + "/health_check", {{
                            method: 'GET',
                            cache: 'no-cache',
                            signal: controller.signal
                        }});
                    }} finally {{
                        clearTimeout(timeoutId);
                    }}
                    if (response && response.ok) {{
                        let instance = '';
                        try {{
                            const data = await response.clone().json();
                            instance = (data && data.instance) || '';
                        }} catch (e) {{}}
                        // 找到可用后端：重置扫描状态
                        failoverState.cursor = null;
                        failoverState.failedRounds = 0;
                        failoverState.nextScanAt = 0;
                        return {{host: host, port: port, instance: instance}};
                    }}
                }} catch (e) {{
                    // 该端口无服务，继续扫描
                }}
            }}
            failoverState.failedRounds++;
            // 本轮失败且窗口已扫完：游标重置，下一轮从头再扫（否则游标停在窗口外，
            // 后续轮次的循环条件 cursor<=hi 恒为假，扫描永远空转）
            if (failoverState.cursor > hi) failoverState.cursor = null;
            return null;
        }}
        
        // 获取当前端口号
        function getCurrentPort() {{
            const url = SAVE_PROGRESS_URL || LOAD_PROGRESS_URL;
            if (!url) return {browser_server_port};
            
            try {{
                const parsed = new URL(url);
                return parseInt(parsed.port) || {browser_server_port};
            }} catch (e) {{
                return {browser_server_port};
            }}
        }}
        
        // 获取当前服务器信息
        function getCurrentServerInfo() {{
            const url = SAVE_PROGRESS_URL || LOAD_PROGRESS_URL;
            // 使用配置的默认端口而不是硬编码的80
            const defaultPort = {browser_server_port};
            const defaultHost = '{browser_server_host}';
            
            if (!url) return {{host: defaultHost, port: defaultPort}};
            
            try {{
                const parsed = new URL(url);
                return {{
                    host: parsed.hostname || defaultHost,
                    port: parseInt(parsed.port) || defaultPort
                }};
            }} catch (e) {{
                return {{host: defaultHost, port: defaultPort}};
            }}
        }}

        // 获取后端状态提示
        function getBackendStatusText() {{
            return isBackendOnline ? '' : t('browser_reader.backend_offline');
        }}
        
        // 更新服务器连接信息显示
        function updateServerConnectionInfo() {{
            const serverAddressElement = document.getElementById('serverAddressText');
            const connectionModeElement = document.getElementById('connectionModeText');
            
            if (serverAddressElement && connectionModeElement) {{
                try {{
                    // 使用配置的默认值而不是硬编码
                    let serverAddress = '{browser_server_host}:{browser_server_port}'; // 默认值
                    let connectionMode = '离线模式';
                    let modeColor = '#9E9E9E'; // 灰色
                    
                    // 如果有配置的服务器URL，使用配置的地址
                    if (typeof SAVE_PROGRESS_URL !== 'undefined' && SAVE_PROGRESS_URL) {{
                        try {{
                            console.log('更新服务器信息 - SAVE_PROGRESS_URL:', SAVE_PROGRESS_URL);
                            const serverUrl = new URL(SAVE_PROGRESS_URL);
                            const host = serverUrl.hostname || 'localhost';
                            // 处理端口：serverUrl.port在没有指定端口时返回空字符串
                            let port = serverUrl.port;
                            console.log('更新服务器信息 - 原始端口值:', port, typeof port);
                            if (!port || port === '') {{
                                // 使用配置的默认端口而不是硬编码
                                port = '{browser_server_port}';
                                console.log('更新服务器信息 - 使用配置端口:', port);
                            }}
                            serverAddress = host + ':' + port;
                            console.log('更新服务器信息 - 最终服务器地址:', serverAddress);
                            
                            // 根据端口设置连接模式
                            if (port === '54321') {{
                                connectionMode = '固定端口模式';
                                modeColor = '#4CAF50'; // 绿色
                            }} else if (port >= 10000 && port <= 60000) {{
                                connectionMode = '随机端口模式';
                                modeColor = '#FF9800'; // 橙色
                            }} else {{
                                connectionMode = '端口 ' + port;
                                modeColor = '#2196F3'; // 蓝色
                            }}
                        }} catch (e) {{
                            console.warn('解析SAVE_PROGRESS_URL失败:', e);
                            connectionMode = '配置解析错误';
                            modeColor = '#F44336'; // 红色
                        }}
                    }} else {{
                        // 没有配置URL，尝试从当前页面获取
                        try {{
                            const currentUrl = window.location.href;
                            const url = new URL(currentUrl);
                            const host = url.hostname || 'localhost';
                            const port = url.port || '{browser_server_port}';
                            serverAddress = host + ':' + port;
                        }} catch (e) {{
                            console.warn('解析当前URL失败:', e);
                        }}
                    }}
                    
                    // 更新显示
                    serverAddressElement.textContent = serverAddress;
                    serverAddressElement.style.color = isBackendOnline ? '#4CAF50' : '#F44336';
                    connectionModeElement.textContent = connectionMode;
                    connectionModeElement.style.color = modeColor;
                }} catch (error) {{
                    console.error('更新服务器连接信息失败:', error);
                    serverAddressElement.textContent = '连接信息获取失败';
                    connectionModeElement.textContent = '未知';
                    connectionModeElement.style.color = '#F44336';
                }}
            }}
        }}
        
        // 在页面加载完成后更新服务器信息
        let brPrevBackendOnline = false;
        document.addEventListener('DOMContentLoaded', function() {{
            updateServerConnectionInfo();
            
            // 立即检查后端状态
            checkBackendStatus().then(isOnline => {{
                if (!isOnline) {{
                    console.log('后端离线，将在用户操作时尝试重连');
                }}
                brPrevBackendOnline = !!isOnline;
            }});
            
            // 连接信息已在 checkBackendStatus 内更新，移除独立的 5 秒轮询定时器
            // 每30秒检查一次后端状态（探测带超时与退避，见 checkBackendStatus）
            // P6.5：仅当状态由离线变在线时统一补传待传队列，已在线不重复 flush
            setInterval(function() {{
                checkBackendStatus().then(function(online) {{
                    const nowOnline = !!online;
                    if (window.BRSyncQueue) {{
                        window.BRSyncQueue.onReconnect(brPrevBackendOnline, nowOnline);
                    }}
                    brPrevBackendOnline = nowOnline;
                }});
            }}, 30000);
        }});
        
        // 切换工具栏收缩/展开
        function toggleToolbar() {{
            const toolbar = document.getElementById('toolbar');
            const icon = document.getElementById('toolbarToggleIcon');
            
            toolbar.classList.toggle('collapsed');
            
            if (toolbar.classList.contains('collapsed')) {{
                icon.textContent = '︾';
                showNotification(t('browser_reader.toolbar_hidden'));
            }} else {{
                icon.textContent = '︽';
                showNotification(t('browser_reader.toolbar_expanded'));
            }}
            
            // 更新 toolbar-toggle-container 的位置
            updateToolbarTogglePosition();
        }}
        
        // 动态更新 toolbar-toggle-container 的位置，使其始终跟随在 toolbar 底部
        function updateToolbarTogglePosition() {{
            const toolbar = document.getElementById('toolbar');
            const toggleContainer = document.getElementById('toolbarToggleContainer');
            
            if (toolbar && toggleContainer) {{
                if (toolbar.classList.contains('collapsed')) {{
                    // 如果工具栏收缩，将按钮容器定位到屏幕顶部
                    toggleContainer.style.top = '0px';
                }} else {{
                    // 如果工具栏展开，将按钮容器定位到工具栏底部
                    const toolbarHeight = toolbar.offsetHeight;
                    toggleContainer.style.top = toolbarHeight + 'px';
                }}
            }}
        }}
        
        // 修改字体大小
        function changeFontSize(delta) {{
            const body = document.body;
            const currentSize = parseInt(getComputedStyle(body).fontSize);
            body.style.fontSize = (currentSize + delta) + 'px';
            currentSettings['font_size'] = String(currentSize + delta);
            saveSettings();
            
            // 如果在翻页模式，更新翻页样式
            if (isPaginationMode) {{
                updatePaginationStyles(currentSettings);
            }}
        }}

        // 切换字体设置面板
        function toggleFontSettings() {{
            const panel = document.getElementById('fontSettingsPanel');
            panel.style.display = panel.style.display === 'none' ? 'block' : 'none';
        }}

        // 修改字体
        function changeFontFamily(fontKey) {{
            const fontFamilies = {str(BrowserReader.FONT_FAMILIES)};
            const font = fontFamilies[fontKey];
            if (font) {{
                document.body.style.fontFamily = font.value;
                currentSettings['font_family'] = font.value;
                saveSettings();
                
                // 如果在翻页模式，更新翻页样式
                if (isPaginationMode) {{
                    updatePaginationStyles(currentSettings);
                }}
            }}
        }}

        // 切换加粗
        function toggleBold() {{
            const btn = document.getElementById('boldBtn');
            const isBold = document.body.style.fontWeight === 'bold';
            document.body.style.fontWeight = isBold ? 'normal' : 'bold';
            currentSettings['font_weight'] = isBold ? 'normal' : 'bold';
            btn.classList.toggle('active', !isBold);
            saveSettings();
        }}

        // 切换倾斜
        function toggleItalic() {{
            const btn = document.getElementById('italicBtn');
            const isItalic = document.body.style.fontStyle === 'italic';
            document.body.style.fontStyle = isItalic ? 'normal' : 'italic';
            currentSettings['font_style'] = isItalic ? 'normal' : 'italic';
            btn.classList.toggle('active', !isItalic);
            saveSettings();
        }}

        // 切换下划线
        function toggleUnderline() {{
            const btn = document.getElementById('underlineBtn');
            const isUnderline = document.body.style.textDecoration === 'underline';
            document.body.style.textDecoration = isUnderline ? 'none' : 'underline';
            currentSettings['text_decoration'] = isUnderline ? 'none' : 'underline';
            btn.classList.toggle('active', !isUnderline);
            saveSettings();
        }}

        // 修改字体颜色
        function changeFontColor(color) {{
            document.body.style.color = color;
            // 同步更新 CSS 变量，使标题等写死颜色的元素也联动变化
            document.documentElement.style.setProperty('--reader-text', color);
            document.documentElement.style.setProperty('--reader-title', color);
            currentSettings['text'] = color;
            currentSettings['title'] = color;
            saveSettings();
            
            // 如果在翻页模式，更新翻页样式
            if (isPaginationMode) {{
                updatePaginationStyles(currentSettings);
            }}
        }}
        
        // 修改背景颜色
        function changeBackgroundColor(color) {{
            document.body.style.backgroundColor = color;
            currentSettings['background'] = color;
            saveSettings();
            
            // 如果在翻页模式，更新翻页样式
            if (isPaginationMode) {{
                updatePaginationStyles(currentSettings);
            }}
        }}

        // 修改字间距
        function changeLetterSpacing(value) {{
            document.body.style.letterSpacing = value + 'px';
            currentSettings['letter_spacing'] = value;
            document.getElementById('letterSpacingValue').textContent = value;
            saveSettings();
        }}

        // 修改词间距
        function changeWordSpacing(value) {{
            document.body.style.wordSpacing = value + 'px';
            currentSettings['word_spacing'] = value;
            document.getElementById('wordSpacingValue').textContent = value;
            saveSettings();
        }}

        // 修改对齐方式
        function changeTextAlign(align) {{
            document.body.style.textAlign = align;
            currentSettings['text_align'] = align;
            saveSettings();
        }}

        // 重置字体设置
        function resetFontSettings() {{
            const defaultSettings = themes['light'];

            document.body.style.fontWeight = 'normal';
            document.body.style.fontStyle = 'normal';
            document.body.style.textDecoration = 'none';
            document.body.style.letterSpacing = '0px';
            document.body.style.wordSpacing = '0px';
            document.body.style.textAlign = 'justify';

            currentSettings['font_weight'] = 'normal';
            currentSettings['font_style'] = 'normal';
            currentSettings['text_decoration'] = 'none';
            currentSettings['letter_spacing'] = '0';
            currentSettings['word_spacing'] = '0';
            currentSettings['text_align'] = 'justify';

            document.getElementById('boldBtn').classList.remove('active');
            document.getElementById('italicBtn').classList.remove('active');
            document.getElementById('underlineBtn').classList.remove('active');
            document.getElementById('letterSpacingValue').textContent = '0';
            document.getElementById('wordSpacingValue').textContent = '0';

            saveSettings();
            showNotification(t('browser_reader.font_settings_reset'));
        }}

        // 标注（高亮/笔记/书签）按书籍隔离存储
        function bookStorageKey(base) {{
            var id = (typeof BOOK_ID !== 'undefined' && BOOK_ID) ? BOOK_ID
                     : ((typeof BOOK !== 'undefined' && BOOK) ? BOOK : 'book');
            return base + '__' + id;
        }}
        function loadBookArr(base) {{
            var k = bookStorageKey(base);
            if (localStorage.getItem(k) === null) {{
                // 一次性迁移：把旧的全局数据并入当前书籍
                var old = localStorage.getItem(base);
                if (old !== null) {{ try {{ localStorage.setItem(k, old); localStorage.removeItem(base); }} catch(e){{}} }}
            }}
            try {{ return JSON.parse(localStorage.getItem(k) || '[]'); }} catch(e) {{ return []; }}
        }}
        function saveBookArr(base, arr) {{
            try {{ localStorage.setItem(bookStorageKey(base), JSON.stringify(arr)); }} catch(e){{}}
        }}

        // 高亮模式
        let isHighlightMode = false;
        let highlights = loadBookArr('reader_highlights');

        function toggleHighlightMode() {{
            isHighlightMode = !isHighlightMode;
            const btn = event.target;
            btn.classList.toggle('active', isHighlightMode);

            if (isHighlightMode) {{
                document.body.style.cursor = 'text';
                showNotification(t('browser_reader.highlight_mode_entered'));
            }} else {{
                document.body.style.cursor = 'default';
                showNotification(t('browser_reader.highlight_mode_exited'));
            }}
        }}

        function addHighlight() {{
            const selection = window.getSelection();
            if (selection.rangeCount > 0 && !selection.isCollapsed) {{
                const range = selection.getRangeAt(0);
                const text = selection.toString();
                const content = getContentEl();
                // 记录选中文字在正文中的“纯净”字符偏移，供刷新后重绘
                const start = content ? getCleanOffset(content, range.startContainer, range.startOffset) : null;
                const end = content ? getCleanOffset(content, range.endContainer, range.endOffset) : null;
                const id = Date.now();
                try {{
                    if (wrapRangeWithHighlight(range, id)) {{
                        selection.removeAllRanges();
                        highlights.push({{
                            id: id,
                            text: text,
                            start: start,
                            end: end,
                            position: Math.floor(window.scrollY)
                        }});
                        saveBookArr('reader_highlights', highlights);
                        updateHighlightsList();
                        showNotification(t('browser_reader.highlight_added'));
                    }} else {{
                        showNotification(t('browser_reader.highlight_add_failed'));
                    }}
                }} catch (e) {{
                    console.error('添加高亮失败:', e);
                    showNotification(t('browser_reader.highlight_add_failed'));
                }}
            }}
        }}

        // 创建高亮元素
        function buildHighlightEl(id) {{
            const span = document.createElement('span');
            span.className = 'highlight';
            span.dataset.id = id;
            return span;
        }}

        // 将一段 Range 包裹为高亮（沿用 surroundContents：跨块选区会安全抛错跳过）
        function wrapRangeWithHighlight(range, id) {{
            const span = buildHighlightEl(id);
            try {{
                range.surroundContents(span);
                return true;
            }} catch (e) {{
                console.warn('高亮包裹跳过（不支持跨块选区）:', e);
                return false;
            }}
        }}

        // 依据字符偏移在正文重绘单条高亮
        function reapplyHighlight(h) {{
            const content = getContentEl();
            if (!content || h.start == null || h.end == null) return;
            const text = content.textContent || '';
            if (h.end > text.length) return;
            // 校验原文匹配，避免把其他内容错套高亮
            if (h.text) {{
                const at = text.slice(h.start, h.end).replace(/\\s+/g, '');
                if (at !== h.text.replace(/\\s+/g, '')) return;
            }}
            const startPos = getNodeAtOffset(content, h.start);
            const endPos = getNodeAtOffset(content, h.end);
            if (!startPos.node || !endPos.node) return;
            let range;
            try {{
                range = document.createRange();
                range.setStart(startPos.node, startPos.offset);
                range.setEnd(endPos.node, endPos.offset);
            }} catch (e) {{ return; }}
            wrapRangeWithHighlight(range, h.id);
        }}

        // 重绘全部高亮（幂等：先移除已有高亮包裹）
        function reapplyAllHighlights() {{
            const content = getContentEl();
            if (!content) return;
            content.querySelectorAll('.highlight').forEach(el => {{ el.outerHTML = el.textContent; }});
            highlights.filter(h => h.start != null && h.end != null)
                      .sort((a, b) => b.start - a.start)
                      .forEach(reapplyHighlight);
        }}

        function updateHighlightsList() {{
            const list = document.getElementById('highlightsList');
            if (!list) return;

            list.innerHTML = '';
            highlights.forEach((h, index) => {{
                const item = document.createElement('div');
                item.className = 'note-item';
                item.innerHTML = '<div class="note-text">' + h.text.substring(0, 50) + '...</div>' +
                                    '<span class="note-delete" onclick="deleteHighlight(' + h.id + ')">×</span>';
                item.onclick = (e) => {{
                    if (e.target.className !== 'note-delete') {{
                        const el = document.querySelector('.highlight[data-id="' + h.id + '"]');
                        if (el) el.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
                    }}
                }};
                list.appendChild(item);
            }});
        }}

        function deleteHighlight(id) {{
            highlights = highlights.filter(h => h.id !== id);
            saveBookArr('reader_highlights', highlights);

            document.querySelectorAll('.highlight[data-id="' + id + '"]').forEach(el => {{
                el.outerHTML = el.textContent;
            }});

            updateHighlightsList();
            showNotification(t('browser_reader.highlight_deleted'));
        }}

        // 笔记功能
        let notes = loadBookArr('reader_notes');
        let currentNoteTab = 'highlights';

        function toggleNotesMode() {{
            const panel = document.getElementById('notesPanel');
            panel.style.display = panel.style.display === 'none' ? 'block' : 'none';
            updateHighlightsList();
            updateBookmarksList();
            updateNotesList();
        }}

        function closeNotesPanel() {{
            document.getElementById('notesPanel').style.display = 'none';
        }}

        function switchNotesTab(tab) {{
            currentNoteTab = tab;

            document.querySelectorAll('.tab-btn').forEach(btn => btn.classList.remove('active'));
            event.target.classList.add('active');

            document.querySelectorAll('.notes-content').forEach(content => content.style.display = 'none');
            document.getElementById(tab + 'Tab').style.display = 'block';

            if (tab === 'highlights') {{
                updateHighlightsList();
            }} else if (tab === 'bookmarks') {{
                updateBookmarksList();
            }} else if (tab === 'notes') {{
                updateNotesList();
            }}
        }}

        function addNote() {{
            // 面板里的“随手记”：不锚定原文，只记录一段想法
            const input = document.getElementById('noteInput');
            const text = input.value.trim();

            if (!text) {{
                showNotification(t('browser_reader.note_empty'));
                return;
            }}

            const note = {{
                id: Date.now(),
                quote: '',
                text: text,
                position: Math.floor(window.scrollY),
                time: new Date().toLocaleString()
            }};

            notes.push(note);
            saveBookArr('reader_notes', notes);

            input.value = '';
            updateNotesList();
            showNotification(t('browser_reader.note_added'));
        }}

        function ensureNotePopover() {{
            let pop = document.getElementById('notePopover');
            if (!pop) {{
                pop = document.createElement('div');
                pop.id = 'notePopover';
                document.body.appendChild(pop);
            }}
            return pop;
        }}

        function closeNotePopover() {{
            const pop = document.getElementById('notePopover');
            if (pop) pop.style.display = 'none';
        }}

        function positionNotePopover(pop, rect) {{
            pop.style.display = 'block';
            const h = pop.offsetHeight || 160;
            let top = (rect && rect.top > 0) ? (rect.top - h - 8) : (window.innerHeight / 2);
            if (top < 10) top = (rect ? (rect.bottom + 8) : 80);
            let left = (rect ? rect.left : (window.innerWidth / 2)) - 140;
            left = Math.max(10, Math.min(left, window.innerWidth - 300));
            pop.style.top = top + 'px';
            pop.style.left = left + 'px';
        }}

        // 计算 (node, offset) 在 container 内的“纯净”字符偏移（忽略已插入的笔记图标）
        function getCleanOffset(container, node, offset) {{
            let total = 0;
            const walker = document.createTreeWalker(container, NodeFilter.SHOW_ALL, null);
            let n;
            while ((n = walker.nextNode())) {{
                if (n === node) {{
                    if (n.nodeType === 3) total += offset;
                    break;
                }}
                if (n.nodeType === 3) {{
                    if (n.parentNode && n.parentNode.closest && n.parentNode.closest('.note-anchor')) continue;
                    total += n.textContent.length;
                }}
            }}
            return total;
        }}

        // 根据纯净字符偏移，找到对应的文本节点与节点内偏移
        function getNodeAtOffset(container, target) {{
            let total = 0;
            const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT, null);
            let n, last = null;
            while ((n = walker.nextNode())) {{
                // 跳过笔记图标标记，保持与 getCleanOffset 一致的“纯净”偏移
                if (n.parentNode && n.parentNode.closest && n.parentNode.closest('.note-anchor')) continue;
                const len = n.textContent.length;
                if (total + len >= target) {{ return {{ node: n, offset: target - total }}; }}
                total += len;
                last = n;
            }}
            return {{ node: last, offset: last ? last.textContent.length : 0 }};
        }}

        // 创建笔记图标元素（不含位置偏移）
        function buildNoteAnchorEl(id) {{
            const span = document.createElement('span');
            span.className = 'note-anchor';
            span.dataset.noteId = id;
            const marker = document.createElement('sup');
            marker.className = 'note-marker';
            marker.textContent = '✎';
            span.appendChild(marker);
            return span;
        }}

        // 在选中位置插入笔记图标，返回其纯净字符偏移（供持久化）
        function applyNoteAnchor(range, id) {{
            const content = getContentEl();
            const r = range.cloneRange();
            r.collapse(false); // 折叠到选区末尾，让图标紧跟在被批注文字之后
            const offset = content ? getCleanOffset(content, r.startContainer, r.startOffset) : null;
            const span = buildNoteAnchorEl(id);
            try {{ r.insertNode(span); }} catch (e) {{ console.error('笔记锚点插入失败', e); }}
            return offset;
        }}

        // 在正文里按纯净文本定位引用文字的起始（节点+偏移），用于 offset 缺失时的兜底重绘
        function findQuotePosition(container, quote) {{
            const norm = function(s) {{ return (s || '').replace(/\\s+/g, ''); }};
            const q = norm(quote);
            if (!q) return null;
            const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT, null);
            const nodes = [];
            let n;
            while ((n = walker.nextNode())) {{
                if (n.parentNode && n.parentNode.closest && n.parentNode.closest('.note-anchor')) continue;
                nodes.push(n);
            }}
            let full = '';
            for (let i = 0; i < nodes.length; i++) full += norm(nodes[i].textContent);
            const idx = full.indexOf(q);
            if (idx < 0) return null;
            // 返回引用文字的【末尾】位置，与 applyNoteAnchor（折叠到选区末尾）保持一致，
            // 这样在内容漂移需要兜底定位时，图标也落在选区末尾而非开头。
            const endIdx = idx + q.length;
            let acc = 0;
            for (let i = 0; i < nodes.length; i++) {{
                const rn = norm(nodes[i].textContent);
                if (acc + rn.length >= endIdx) {{
                    let target = endIdx - acc, rawPos = 0, got = 0;
                    const raw = nodes[i].textContent;
                    for (let j = 0; j < raw.length && got < target; j++) {{
                        if (/\\s/.test(raw[j])) {{ rawPos++; continue; }}
                        got++; rawPos++;
                    }}
                    return {{ node: nodes[i], offset: rawPos }};
                }}
                acc += rn.length;
            }}
            return null;
        }}

        // 在正文某偏移处重绘单个笔记图标（内容被重新渲染后调用）
        function reapplyNoteAnchor(note) {{
            const content = getContentEl();
            if (!content) return;
            let pos = null;
            if (note.offset != null) {{
                const text = content.textContent || '';
                if (note.offset > text.length) {{
                    // 偏移超出正文范围（内容长度变化），改用引用文字兜底定位
                    if (note.quote) pos = findQuotePosition(content, note.quote);
                }} else {{
                    // 校验该偏移处文本是否与引用原文匹配，避免把其他书的笔记错放到当前内容；
                    // 注意：note.offset 记录的是选区【末尾】的干净偏移（applyNoteAnchor 用
                    // r.collapse(false) 折叠到末尾），引用文字应结束于该偏移，而非开始于该偏移。
                    if (note.quote) {{
                        const start = Math.max(0, note.offset - note.quote.length);
                        const at = text.slice(start, note.offset).replace(/\\s+/g, '');
                        if (at !== note.quote.replace(/\\s+/g, '')) {{
                            console.warn('笔记偏移与引用文字不一致，尝试按引用文字重定位', note.id);
                            pos = findQuotePosition(content, note.quote);
                        }}
                    }}
                    if (!pos) pos = getNodeAtOffset(content, note.offset);
                }}
            }} else if (note.quote) {{
                // 兜底：早期版本未记录 offset 时，按引用文字定位（可能在内容变动后失效）
                pos = findQuotePosition(content, note.quote);
            }}
            if (!pos || !pos.node) return;
            const span = buildNoteAnchorEl(note.id);
            try {{
                const after = pos.node.splitText(pos.offset);
                pos.node.parentNode.insertBefore(span, after);
            }} catch (e) {{ console.error('笔记锚点重绘失败', e); }}
        }}

        // 重绘全部笔记图标（幂等：先清除已存在的图标）
        function reapplyAllNoteAnchors() {{
            const content = getContentEl();
            if (!content) return;
            content.querySelectorAll('.note-anchor').forEach(el => el.remove());
            const sorted = notes.filter(function(n) {{ return n.offset != null || (n.quote && n.quote.trim()); }})
                                .sort(function(a, b) {{ return (b.offset || 0) - (a.offset || 0); }});
            sorted.forEach(function(note) {{ reapplyNoteAnchor(note); }});
        }}

        function openNoteEditor(range, rect, quote) {{
            const pop = ensureNotePopover();
            pop.innerHTML = '';
            const q = document.createElement('div');
            q.className = 'np-quote';
            q.textContent = quote;
            const ta = document.createElement('textarea');
            ta.className = 'np-input';
            ta.placeholder = (typeof t === 'function' ? t('browser_reader.note_placeholder') : '输入笔记内容...');
            const actions = document.createElement('div');
            actions.className = 'np-actions';
            const cancel = document.createElement('button');
            cancel.textContent = (typeof t === 'function' ? t('common.cancel') : '取消');
            const save = document.createElement('button');
            save.className = 'np-primary';
            save.textContent = (typeof t === 'function' ? t('common.save') : '保存');
            actions.appendChild(cancel);
            actions.appendChild(save);
            pop.appendChild(q);
            pop.appendChild(ta);
            pop.appendChild(actions);
            positionNotePopover(pop, rect);
            ta.focus();
            cancel.onclick = (e) => {{ e.stopPropagation(); closeNotePopover(); }};
            save.onclick = (e) => {{
                e.stopPropagation();
                const content = ta.value.trim();
                if (!content) {{ showNotification(t('browser_reader.note_empty')); return; }}
                const note = {{
                    id: Date.now(),
                    quote: quote,
                    text: content,
                    offset: null,
                    position: Math.floor(window.scrollY),
                    time: new Date().toLocaleString()
                }};
                notes.push(note);
                try {{ note.offset = applyNoteAnchor(range, note.id); }} catch (err) {{ console.error('笔记锚定失败', err); }}
                saveBookArr('reader_notes', notes);
                scheduleAnnotationSync();
                closeNotePopover();
                updateNotesList();
                showNotification(t('browser_reader.note_added'));
            }};
        }}

        function openNoteViewer(note, el) {{
            const pop = ensureNotePopover();
            const rect = el.getBoundingClientRect();
            pop.innerHTML = '';
            if (note.quote) {{
                const q = document.createElement('div');
                q.className = 'np-quote';
                q.textContent = note.quote;
                pop.appendChild(q);
            }}
            const body = document.createElement('div');
            body.className = 'np-text';
            body.textContent = note.text;
            pop.appendChild(body);
            const actions = document.createElement('div');
            actions.className = 'np-actions';
            const del = document.createElement('button');
            del.textContent = (typeof t === 'function' ? t('common.delete') : '删除');
            const closeBtn = document.createElement('button');
            closeBtn.textContent = (typeof t === 'function' ? t('common.close') : '关闭');
            actions.appendChild(del);
            actions.appendChild(closeBtn);
            pop.appendChild(actions);
            positionNotePopover(pop, rect);
            del.onclick = (e) => {{ e.stopPropagation(); deleteNote(note.id); closeNotePopover(); }};
            closeBtn.onclick = (e) => {{ e.stopPropagation(); closeNotePopover(); }};
        }}

        function updateNotesList() {{
            const list = document.getElementById('notesList');
            if (!list) return;

            list.innerHTML = '';
            notes.forEach(note => {{
                const item = document.createElement('div');
                item.className = 'note-item';
                const quoteHtml = note.quote ? '<div class="note-quote">' + escapeHtml(note.quote) + '</div>' : '';
                item.innerHTML = '<span class="note-delete" onclick="deleteNote(' + note.id + ')">×</span>' +
                                    '<div class="note-text">' + escapeHtml(note.text) + '</div>' +
                                    quoteHtml +
                                    '<div class="note-time">' + (note.time || '') + '</div>';
                item.onclick = (e) => {{
                    if (e.target.className !== 'note-delete') {{
                        window.scrollTo({{ top: note.position, behavior: 'smooth' }});
                    }}
                }};
                list.appendChild(item);
            }});
        }}

        function deleteNote(id) {{
            notes = notes.filter(n => n.id !== id);
            saveBookArr('reader_notes', notes);

            document.querySelectorAll('.note-anchor[data-note-id="' + id + '"]').forEach(el => {{ el.remove(); }});

            updateNotesList();
            showNotification(t('browser_reader.note_deleted'));
        }}

        // 点击正文高亮可删除；点击笔记锚点可查看/删除笔记
        document.addEventListener('click', function(e) {{
            if (e.target.closest && e.target.closest('#notePopover')) return;
            closeNotePopover();

            const anchor = e.target.closest && e.target.closest('.note-anchor');
            if (anchor && anchor.dataset.noteId) {{
                const id = Number(anchor.dataset.noteId);
                const note = notes.find(function(n) {{ return n.id === id; }});
                if (note) openNoteViewer(note, anchor);
                return;
            }}

            const hl = e.target.closest && e.target.closest('.highlight');
            if (hl && hl.dataset.id) {{
                deleteHighlight(Number(hl.dataset.id));
                return;
            }}
        }});

        function updateBookmarksList() {{
            const list = document.getElementById('bookmarksList');
            if (!list) return;

            const savedBookmarks = loadBookArr('reader_bookmarks');
            list.innerHTML = '';

            savedBookmarks.forEach((bm, index) => {{
                const item = document.createElement('div');
                item.className = 'note-item';
                const bookmarkText = typeof t === 'function' ? t('browser_reader.bookmark_item', {{number: index + 1}}) : ('书签 ' + (index + 1));
                const bookmarkTime = new Date(bm.time).toLocaleString();
                item.innerHTML = '<span class="note-delete" onclick="deleteBookmark(' + bm.id + ')">×</span>' +
                                    '<div class="note-text">' + bookmarkText + '</div>' +
                                    '<div class="note-time">' + bookmarkTime + '</div>';
                item.onclick = (e) => {{
                    if (e.target.className !== 'note-delete') {{
                        window.scrollTo({{ top: bm.position, behavior: 'smooth' }});
                    }}
                }};
                list.appendChild(item);
            }});
        }}

        function addBookmark() {{
            if (!checkPermission('bookmark.write')) {{
                return;
            }}
            
            const savedBookmarks = loadBookArr('reader_bookmarks');

            const bookmark = {{
                id: Date.now(),
                position: Math.floor(window.scrollY),
                time: Date.now()
            }};

            savedBookmarks.push(bookmark);
            saveBookArr('reader_bookmarks', savedBookmarks);

            updateBookmarksList();
            showNotification(t('common.bookmark_added'));
        }}

        function deleteBookmark(id) {{
            if (!checkPermission('bookmark.delete')) {{
                return;
            }}
            
            const savedBookmarks = loadBookArr('reader_bookmarks');
            const filtered = savedBookmarks.filter(b => b.id !== id);
            saveBookArr('reader_bookmarks', filtered);
            updateBookmarksList();
            showNotification(t('common.bookmark_deleted'));
        }}

        // 显示通知
        function showNotification(message) {{
            const notification = document.createElement('div');
            notification.style.cssText = `
                position: fixed;
                top: 20px;
                left: 50%;
                transform: translateX(-50%);
                background: rgba(0, 0, 0, 0.8);
                color: white;
                padding: 12px 24px;
                border-radius: 4px;
                z-index: 3000;
                animation: fadeInOut 2s ease-in-out;
            `;
            notification.textContent = message;
            document.body.appendChild(notification);

            setTimeout(() => {{
                notification.remove();
            }}, 2000);
        }}

        // 监听文本选择事件，在高亮模式下自动添加高亮
        document.addEventListener('mouseup', function(e) {{
            if (isHighlightMode && e.target.id !== 'highlight' && !e.target.classList.contains('highlight')) {{
                const selection = window.getSelection();
                if (selection.rangeCount > 0 && !selection.isCollapsed) {{
                    const rect = selection.getRangeAt(0).getBoundingClientRect();
                    const btn = document.createElement('button');
                    btn.textContent = '高亮';
                    btn.style.cssText = 'position: fixed;' +
                        'top: ' + (rect.top - 40) + 'px;' +
                        'left: ' + rect.left + 'px;' +
                        'background: rgba(100, 149, 237, 0.9);' +
                        'color: white;' +
                        'border: none;' +
                        'padding: 5px 10px;' +
                        'border-radius: 4px;' +
                        'cursor: pointer;' +
                        'z-index: 2000;';
                    btn.onclick = function() {{
                        addHighlight();
                        btn.remove();
                    }};
                    document.body.appendChild(btn);

                    setTimeout(() => {{
                        if (document.body.contains(btn)) {{
                            btn.remove();
                        }}
                    }}, 3000);
                }}
            }}
        }});

        // 切换主题
        function changeTheme(theme) {{
            const selectedTheme = themes[theme];
            
            document.body.style.backgroundColor = selectedTheme.background;
            document.body.style.color = selectedTheme.text;
            // 同步更新 CSS 变量，使标题等写死颜色的元素也随主题联动变化
            document.documentElement.style.setProperty('--reader-text', selectedTheme.text);
            document.documentElement.style.setProperty('--reader-title', selectedTheme.title);
            document.documentElement.style.setProperty('--reader-bg', selectedTheme.background);
            document.body.style.fontSize = selectedTheme.font_size + 'px';
            document.body.style.lineHeight = selectedTheme.line_height;
            document.body.style.fontFamily = selectedTheme.font_family;
            
            currentSettings = {{...selectedTheme}};
            
            // 更新UI控件
            const themeSelect = document.getElementById('themeSelect');
            if (themeSelect) {{
                themeSelect.value = getThemeName(selectedTheme);
            }}
            
            // 如果在翻页模式，更新翻页样式
            if (isPaginationMode) {{
                updatePaginationStyles(currentSettings);
            }}
            
            saveSettings();
        }}
        
        // 修改行高
        function changeLineHeight(value) {{
            document.body.style.lineHeight = value;
            currentSettings['line_height'] = value;
            saveSettings();
        }}
        
        // 滚动到顶部
        function scrollToTop() {{
            window.scrollTo({{ top: 0, behavior: 'smooth' }});
            updateProgress();
        }}
        
        // 滚动到底部
        function scrollToBottom() {{
            window.scrollTo({{ top: document.body.scrollHeight, behavior: 'smooth' }});
            updateProgress();
        }}
        
        // 直接对内容块级元素应用段落间距（使用 inline style，避免被其它 CSS 覆盖）
        function applyParagraphSpacing(value) {{
            const px = Math.max(0, parseFloat(value) || 0);
            document.documentElement.style.setProperty('--paragraph-spacing', px + 'px');
            const sel = '#content p, #content h1, #content h2, #content h3, #content blockquote, #content li';
            document.querySelectorAll(sel).forEach(function (el) {{
                el.style.marginBottom = px + 'px';
            }});
            const v1 = document.getElementById('paragraphSpacingValue');
            if (v1) v1.textContent = px;
            const v2 = document.getElementById('paragraphSpacingValuePanel');
            if (v2) v2.textContent = px;
            const i1 = document.getElementById('paragraphSpacingInput');
            if (i1 && i1.value != px) i1.value = px;
            const i2 = document.getElementById('paragraphSpacingInputPanel');
            if (i2 && i2.value != px) i2.value = px;
        }}
        
        // 段落间距调节（对应终端阅读器 ] 增大 / [ 减小）
        function changeParagraphSpacing(delta) {{
            const current = parseFloat(currentSettings.paragraph_spacing || 0);
            const newValue = Math.max(0, current + delta);
            currentSettings.paragraph_spacing = String(newValue);
            applyParagraphSpacing(newValue);
            saveSettings();
            if (typeof showNotification === 'function') {{
                showNotification(t('browser_reader.paragraph_spacing_changed', {{ value: newValue }}));
            }}
        }}
        
        // 通过滑块直接设置段落间距绝对值
        function setParagraphSpacing(value) {{
            const newValue = Math.max(0, parseFloat(value) || 0);
            currentSettings.paragraph_spacing = String(newValue);
            applyParagraphSpacing(newValue);
            saveSettings();
        }}
        
        // 切换位置跳转弹窗显示/隐藏
        function togglePositionJump() {{
            const modal = document.getElementById('positionJumpModal');
            const input = document.getElementById('positionJumpInputModal');
            
            if (modal.style.display === 'none' || modal.style.display === '') {{
                modal.style.display = 'block';
                
                // 获取当前滚动位置并设置为百分比
                const scrollTop = window.scrollY;
                const scrollHeight = document.documentElement.scrollHeight - window.innerHeight;
                const currentPercentage = Math.round((scrollTop / scrollHeight) * 100 * 100) / 100; // 保留两位小数
                input.value = currentPercentage.toFixed(2);
                
                // 自动聚焦输入框
                setTimeout(() => {{
                    input.focus();
                    input.select();
                }}, 100);
            }} else {{
                modal.style.display = 'none';
            }}
        }}
        
        // 更新跳转弹窗的语言文本
        function updatePositionJumpTranslations() {{
            if (typeof t === 'function') {{
                document.getElementById('positionJumpTitle').textContent = t('common.position_jump');
                document.getElementById('positionJumpInputLabel').textContent = t('browser_reader.position_jump.input_label');
                document.getElementById('positionJumpInputModal').placeholder = t('browser_reader.position_jump.input_placeholder');
                document.getElementById('positionJumpButton').textContent = t('common.jump');
                document.getElementById('positionJumpButton').title = t('common.jump_to_pos');
                document.getElementById('positionJumpQuickLabel').textContent = t('browser_reader.position_jump.quick_jump_label');
                document.getElementById('positionJump25').textContent = t('browser_reader.position_jump.jump_25');
                document.getElementById('positionJump25').title = t('browser_reader.position_jump.jump_25');
                document.getElementById('positionJump50').textContent = t('browser_reader.position_jump.jump_50');
                document.getElementById('positionJump50').title = t('browser_reader.position_jump.jump_50');
                document.getElementById('positionJump75').textContent = t('browser_reader.position_jump.jump_75');
                document.getElementById('positionJump75').title = t('browser_reader.position_jump.jump_75');
            }}
        }}
        
        // 关闭位置跳转弹窗
        function closePositionJumpModal() {{
            const modal = document.getElementById('positionJumpModal');
            modal.style.display = 'none';
        }}
        
        // 从弹窗跳转到指定位置
        function jumpToPositionFromModal() {{
            const input = document.getElementById('positionJumpInputModal');
            const targetPercentage = parseFloat(input.value);
            
            // 验证输入值
            if (isNaN(targetPercentage) || targetPercentage < 0 || targetPercentage > 100) {{
                const errorMsg = typeof t === 'function' ? t('browser_reader.position_jump.input_error') : '请输入0-100之间的数值（支持小数点后两位）';
                showNotification(errorMsg);
                return;
            }}
            
            // 计算目标滚动位置
            const scrollHeight = document.documentElement.scrollHeight - window.innerHeight;
            const targetScrollTop = Math.round((targetPercentage / 100) * scrollHeight);
            
            // 执行跳转
            window.scrollTo({{ 
                top: targetScrollTop, 
                behavior: 'smooth' 
            }});
            
            // 更新进度
            updateProgress();
            
            // 显示跳转成功提示
            const successMsg = typeof t === 'function' ? t('browser_reader.position_jump.jump_success', {{percentage: targetPercentage.toFixed(2)}}) : '已跳转到 ' + targetPercentage.toFixed(2) + '% 位置';
            showNotification(successMsg);
            
            // 关闭弹窗
            closePositionJumpModal();
        }}
        
        // 从弹窗快速跳转到指定位置
        function quickJumpToFromModal(percentage) {{
            // 计算目标滚动位置
            const scrollHeight = document.documentElement.scrollHeight - window.innerHeight;
            const targetScrollTop = Math.round((percentage / 100) * scrollHeight);
            
            // 执行跳转
            window.scrollTo({{ 
                top: targetScrollTop, 
                behavior: 'smooth' 
            }});
            
            // 更新进度
            updateProgress();
            
            // 显示跳转成功提示
            let successMsg;
            if (typeof t === 'function') {{
                const key = 'browser_reader.position_jump.jump_' + percentage + '_success';
                successMsg = t(key);
            }} else {{
                successMsg = '已跳转到 ' + percentage + '% 位置';
            }}
            showNotification(successMsg);
            
            // 关闭弹窗
            closePositionJumpModal();
        }}
        
        // 跳转到指定位置
        function jumpToPosition() {{
            const input = document.getElementById('positionJumpInput');
            const targetPercentage = parseFloat(input.value);
            
            // 验证输入值
            if (isNaN(targetPercentage) || targetPercentage < 0 || targetPercentage > 100) {{
                showNotification(t('browser_reader.position_input_error'));
                // 恢复当前滚动位置的百分比
                const scrollTop = window.scrollY;
                const scrollHeight = document.documentElement.scrollHeight - window.innerHeight;
                const currentPercentage = Math.round((scrollTop / scrollHeight) * 100 * 100) / 100; // 保留两位小数
                input.value = currentPercentage.toFixed(2);
                return;
            }}
            
            performJump(targetPercentage);
        }}
        
        // 执行跳转的通用函数
        function performJump(targetPercentage) {{
            // 计算目标滚动位置
            const scrollHeight = document.documentElement.scrollHeight - window.innerHeight;
            const targetScrollTop = Math.round((targetPercentage / 100) * scrollHeight);
            
            // 执行跳转
            window.scrollTo({{ 
                top: targetScrollTop, 
                behavior: 'smooth' 
            }});
            
            // 更新进度
            updateProgress();
            
            // 显示跳转成功提示
            showNotification(t('browser_reader.position_jump_success', {{percentage: targetPercentage.toFixed(2)}}));
            
            // 更新输入框的值
            const input = document.getElementById('positionJumpInput');
            input.value = targetPercentage.toFixed(2);
        }}
        
        // 快速跳转到指定位置
        function quickJumpTo(percentage) {{
            performJump(percentage);
        }}
        
        // 处理位置跳转输入框的回车键
        document.addEventListener('DOMContentLoaded', function() {{
            const positionJumpInput = document.getElementById('positionJumpInput');
            if (positionJumpInput) {{
                positionJumpInput.addEventListener('keypress', function(e) {{
                    if (e.key === 'Enter') {{
                        jumpToPosition();
                    }}
                }});
                
                // 限制输入范围
                positionJumpInput.addEventListener('input', function(e) {{
                    let value = parseFloat(e.target.value);
                    if (value > 100) {{
                        e.target.value = 100;
                    }} else if (value < 0) {{
                        e.target.value = 0;
                    }}
                }});
            }}
            
            // 弹窗输入框事件监听
            const positionJumpInputModal = document.getElementById('positionJumpInputModal');
            if (positionJumpInputModal) {{
                positionJumpInputModal.addEventListener('keypress', function(e) {{
                    if (e.key === 'Enter') {{
                        jumpToPositionFromModal();
                    }}
                }});
                
                // 限制输入范围
                positionJumpInputModal.addEventListener('input', function(e) {{
                    let value = parseFloat(e.target.value);
                    if (value > 100) {{
                        e.target.value = 100;
                    }} else if (value < 0) {{
                        e.target.value = 0;
                    }}
                }});
                
                // ESC键关闭弹窗
                positionJumpInputModal.addEventListener('keydown', function(e) {{
                    if (e.key === 'Escape') {{
                        closePositionJumpModal();
                    }}
                }});
            }}
            
            // 添加滚动监听，实时更新位置跳转输入框
            let scrollUpdateTimeout;
            window.addEventListener('scroll', function() {{
                clearTimeout(scrollUpdateTimeout);
                scrollUpdateTimeout = setTimeout(function() {{
                    const positionJump = document.getElementById('positionJump');
                    const positionJumpInput = document.getElementById('positionJumpInput');
                    
                    // 只有在位置跳转面板显示时才更新输入框
                    if (positionJump && positionJump.style.display !== 'none' && positionJumpInput) {{
                        const scrollTop = window.scrollY;
                        const scrollHeight = document.documentElement.scrollHeight - window.innerHeight;
                        const currentPercentage = Math.round((scrollTop / scrollHeight) * 100 * 100) / 100; // 保留两位小数
                        positionJumpInput.value = currentPercentage.toFixed(2);
                    }}
                }}, 100); // 防抖处理，避免频繁更新
            }});
        }});
        
        // 打印内容
        function printContent() {{
            window.print();
        }}

        // 主题管理面板
        function showThemeManager() {{
            const customThemes = JSON.parse(localStorage.getItem('reader_custom_themes') || '{{}}');
            const themeNames = Object.keys(customThemes);
            
            let themesHtml = '';
            themeNames.forEach(name => {{
                themesHtml += '<div class="theme-item" data-theme="' + name + '">' +
                                        '<div class="theme-name">' + name + '</div>' +
                                        '<div class="theme-preview" style="background: ' + customThemes[name].background + '; color: ' + customThemes[name].text + ';">' + (typeof t === 'function' ? t('common.preview') : '预览') + '</div>' +
                                        '<div class="theme-actions">' +
                                            '<button onclick="loadCustomThemeByName(\\'' + name + '\\')">' + (typeof t === 'function' ? t('common.loading_short') : '加载') + '</button>' +
                                            '<button onclick="deleteCustomTheme(\\'' + name + '\\')">' + (typeof t === 'function' ? t('common.delete') : '删除') + '</button>' +
                                        '</div>' +
                                    '</div>';
            }});
            
            if (themeNames.length === 0) {{
                themesHtml = '<div class="no-themes">' + (typeof t === 'function' ? t('browser_reader.no_custom_themes') : '暂无自定义主题') + '</div>';
            }}
            
            const panel = document.createElement('div');
            panel.className = 'settings-panel theme-manager-panel';
            panel.innerHTML = '<div class="settings-content">' +
                    '<h3>' + (typeof t === 'function' ? t('common.theme_manage') : '主题管理') + '</h3>' +
                    '<button class="settings-close" onclick="closeThemeManager()">×</button>' +
                    
                    '<div class="theme-manager-content">' +
                        '<div class="current-theme-info">' +
                            '<h4>当前主题设置</h4>' +
                            '<p>背景色: <span style="display: inline-block; width: 20px; height: 20px; background: ' + currentSettings.background + '; vertical-align: middle;"></span> ' + currentSettings.background + '</p>' +
                            '<p>文字色: <span style="display: inline-block; width: 20px; height: 20px; background: ' + currentSettings.text + '; vertical-align: middle;"></span> ' + currentSettings.text + '</p>' +
                            '<p>字体大小: ' + currentSettings.font_size + 'px</p>' +
                            '<p>行高: ' + currentSettings.line_height + '</p>' +
                        '</div>' +
                        
                        '<div class="theme-actions-top">' +
                            '<button onclick="saveCustomThemeFromManager()">保存当前主题</button>' +
                        '</div>' +
                        
                        '<div class="themes-list">' +
                            '<h4>已保存的主题</h4>' +
                            themesHtml +
                        '</div>' +
                    '</div>' +
                '</div>';
            
            document.body.appendChild(panel);
        }}
        
        function closeThemeManager() {{
            const panel = document.querySelector('.theme-manager-panel');
            if (panel) {{
                panel.remove();
            }}
        }}
        
        // 保存自定义主题
        function saveCustomTheme() {{
            const themeName = prompt(t('browser_reader.theme_name_prompt'), t('browser_reader.default_theme_name'));
            if (!themeName) {{
                showNotification(t('browser_reader.theme_name_empty'));
                return;
            }}

            const customThemes = JSON.parse(localStorage.getItem('reader_custom_themes') || '{{}}');
            customThemes[themeName] = {{...currentSettings}};
            localStorage.setItem('reader_custom_themes', JSON.stringify(customThemes));
            showNotification(t('browser_reader.theme_saved', {{name: themeName}}));
        }}
        
        // 从主题管理器保存主题
        function saveCustomThemeFromManager() {{
            const themeName = prompt(t('browser_reader.theme_name_prompt'), t('browser_reader.default_theme_name'));
            if (!themeName) {{
                showNotification(t('browser_reader.theme_name_empty'));
                return;
            }}

            const customThemes = JSON.parse(localStorage.getItem('reader_custom_themes') || '{{}}');
            customThemes[themeName] = {{...currentSettings}};
            localStorage.setItem('reader_custom_themes', JSON.stringify(customThemes));
            showNotification(t('browser_reader.theme_saved', {{name: themeName}}));
            
            // 刷新主题管理面板
            closeThemeManager();
            showThemeManager();
        }}

        // 加载自定义主题
        function loadCustomTheme() {{
            const customThemes = JSON.parse(localStorage.getItem('reader_custom_themes') || '{{}}');
            const themeNames = Object.keys(customThemes);

            if (themeNames.length === 0) {{
                showNotification('没有已保存的自定义主题');
                return;
            }}

            const themeName = prompt('请选择要加载的主题（输入名称）：\\n' + themeNames.join('\\n'), themeNames[0]);
            if (!themeName || !customThemes[themeName]) {{
                showNotification(t('browser_reader.theme_not_exist'));
                return;
            }}

            applySettings(customThemes[themeName]);
            showNotification(t('browser_reader.theme_loaded', {{name: themeName}}));
        }}
        
        // 通过名称加载自定义主题
        function loadCustomThemeByName(themeName) {{
            const customThemes = JSON.parse(localStorage.getItem('reader_custom_themes') || '{{}}');
            if (!customThemes[themeName]) {{
                showNotification(t('browser_reader.theme_not_exist'));
                return;
            }}

            applySettings(customThemes[themeName]);
            showNotification(t('browser_reader.theme_loaded', {{name: themeName}}));
        }}
        
        // 删除自定义主题
        function deleteCustomTheme(themeName) {{
            if (!confirm('确定要删除主题 "' + themeName + '" 吗？')) {{
                return;
            }}
            
            const customThemes = JSON.parse(localStorage.getItem('reader_custom_themes') || '{{}}');
            delete customThemes[themeName];
            localStorage.setItem('reader_custom_themes', JSON.stringify(customThemes));
            showNotification(t('browser_reader.theme_deleted', {{name: themeName}}));
            
            // 刷新主题管理面板
            closeThemeManager();
            showThemeManager();
        }}

        // 应用设置
        function applySettings(settings) {{
            document.body.style.backgroundColor = settings.background;
            document.body.style.color = settings.text;
            // 同步更新 CSS 变量，使标题等写死颜色的元素也随设置联动变化
            document.documentElement.style.setProperty('--reader-text', settings.text);
            document.documentElement.style.setProperty('--reader-title', settings.title);
            document.documentElement.style.setProperty('--reader-bg', settings.background);
            document.body.style.fontSize = settings.font_size + 'px';
            document.body.style.lineHeight = settings.line_height;
            document.body.style.fontFamily = settings.font_family;
            document.body.style.fontWeight = settings.font_weight;
            document.body.style.fontStyle = settings.font_style;
            document.body.style.textDecoration = settings.text_decoration;
            document.body.style.letterSpacing = settings.letter_spacing + 'px';
            document.body.style.wordSpacing = settings.word_spacing + 'px';
            document.body.style.textAlign = settings.text_align;

            // 段落间距（对应终端阅读器的 ] / [ 调节）
            applyParagraphSpacing(parseFloat(settings.paragraph_spacing || 0));

            // 更新翻页模式的样式
            updatePaginationStyles(settings);

            // 更新UI控件
            const fontColorInput = document.getElementById('fontColorInput');
            const bgColorInput = document.getElementById('bgColorInput');
            const letterSpacingValue = document.getElementById('letterSpacingValue');
            const wordSpacingValue = document.getElementById('wordSpacingValue');
            const themeSelect = document.getElementById('themeSelect');
            
            if (fontColorInput) fontColorInput.value = settings.text;
            if (bgColorInput) bgColorInput.value = settings.background;
            if (letterSpacingValue) letterSpacingValue.textContent = settings.letter_spacing;
            if (wordSpacingValue) wordSpacingValue.textContent = settings.word_spacing;
            if (themeSelect) themeSelect.value = getThemeName(settings);

            // 同步工具栏与字体面板中的其它控件，避免「设置已保存但控件仍显示默认值」的错位
            const lineHeightInput = document.getElementById('lineHeightInput');
            if (lineHeightInput) lineHeightInput.value = settings.line_height;

            const fontFamilySelect = document.getElementById('fontFamilySelect');
            if (fontFamilySelect) {{
                const _ff = {str(BrowserReader.FONT_FAMILIES)};
                for (const _k in _ff) {{ if (_ff[_k].value === settings.font_family) {{ fontFamilySelect.value = _k; break; }} }}
            }}
            const textAlignSelect = document.getElementById('textAlignSelect');
            if (textAlignSelect) textAlignSelect.value = settings.text_align;
            const boldBtn = document.getElementById('boldBtn');
            if (boldBtn) boldBtn.classList.toggle('active', settings.font_weight === 'bold');
            const italicBtn = document.getElementById('italicBtn');
            if (italicBtn) italicBtn.classList.toggle('active', settings.font_style === 'italic');
            const underlineBtn = document.getElementById('underlineBtn');
            if (underlineBtn) underlineBtn.classList.toggle('active', settings.text_decoration === 'underline');
            const paragraphSpacingInputPanel = document.getElementById('paragraphSpacingInputPanel');
            if (paragraphSpacingInputPanel) paragraphSpacingInputPanel.value = settings.paragraph_spacing;

            currentSettings = {{...settings}};
            
            // 只在设置真正改变时才保存
            const currentSettingsStr = JSON.stringify(currentSettings);
            const savedSettingsStr = localStorage.getItem('readerSettings');
            if (currentSettingsStr !== savedSettingsStr) {{
                saveSettings();
            }}
        }}
        
        // 更新翻页模式的进度
        function updatePaginationProgress() {{
            if (!isPaginationMode || pages.length === 0) return;
            
            // 计算进度百分比
            const pageProgress = ((currentPageIndex + 1) / pages.length) * 100;
            
            // 更新进度条
            const progressFill = document.getElementById('progressFill');
            if (progressFill) {{
                progressFill.style.width = pageProgress + '%';
            }}
            
            // 更新进度信息
            const progressInfo = document.getElementById('progressInfo');
            if (progressInfo) {{
                progressInfo.textContent = '进度: ' + pageProgress.toFixed(1) + '% (第' + (currentPageIndex + 1) + '页/共' + pages.length + '页)' + getBackendStatusText();
            }}
            
            // 触发进度保存
            triggerPaginationProgressSave(pageProgress);
        }}
        
        // 触发翻页模式下的进度保存
        function triggerPaginationProgressSave(progress) {{
            // 页面加载冷却期间不保存
            const elapsedTime = Date.now() - pageLoadStartTime;
            if (elapsedTime < pageLoadCooldown) {{
                console.log('页面加载冷却期间,跳过自动保存:', Math.round(elapsedTime / 1000), 's/', Math.round(pageLoadCooldown / 1000), 's');
                return;
            }}

            if (saveProgressTimer) {{
                clearTimeout(saveProgressTimer);
            }}

            saveProgressTimer = setTimeout(() => {{
                savePaginationProgress(progress);
            }}, saveProgressInterval);
        }}
        
        // 加载翻页模式下的进度
        function loadPaginationProgress() {{
            console.log('开始加载翻页模式进度，LOAD_PROGRESS_URL:', LOAD_PROGRESS_URL);
            
            // 优先使用Python端传递的初始进度（仅在首次加载时）
            if (INITIAL_PROGRESS !== null && INITIAL_PROGRESS > 0 && !window.hasLoadedInitialProgress) {{
                console.log('应用Python端传递的初始进度（翻页模式）:', (INITIAL_PROGRESS * 100).toFixed(2) + '%');
                
                const initialData = {{
                    progress: INITIAL_PROGRESS.toFixed(15),
                    scrollTop: 0,
                    scrollHeight: 10000,
                    current_page: Math.floor(INITIAL_PROGRESS * 100),
                    total_pages: 100,
                    word_count: 0,
                    timestamp: Date.now(),
                    isInitial: true
                }};
                
                applyPaginationProgress(initialData, INITIAL_PROGRESS, INITIAL_PROGRESS * 100);
                setLocalProgressData(initialData);
                window.hasLoadedInitialProgress = true;
                return;
            }}
            
            if (!LOAD_PROGRESS_URL) {{
                console.log('LOAD_PROGRESS_URL 为空，尝试加载本地翻页进度');
                loadLocalPaginationProgress();
                return;
            }}

            // 设置超时，如果服务器响应太慢则使用本地进度
            const serverTimeout = setTimeout(() => {{
                console.log('服务器响应超时，尝试加载本地翻页进度');
                loadLocalPaginationProgress();
            }}, 3000); // 3秒超时

            fetch(`${{LOAD_PROGRESS_URL}}?book_id=${{PROGRESS_BOOK_KEY}}`, {{
                method: 'GET',
                headers: {{ 'X-API-Key': READER_SECRET || '' }}
            }})
                .then(response => {{
                    clearTimeout(serverTimeout);
                    console.log('服务器响应状态:', response.status);
                    if (!response.ok) {{
                        throw new Error('服务器响应错误: ' + response.status);
                    }}
                    return response.json();
                }})
                .then(data => {{
                    console.log('加载到的翻页进度数据:', data);
                    if (data && data.progress !== undefined && pages.length > 0) {{
                        // 从数据库加载的是小数(0-1),转换为百分比(0-100)
                        const progressDecimal = parseFloat(data.progress);
                        const loadedProgress = progressDecimal * 100;  // 转换为百分比

                        // 验证进度是否有效
                        if (isNaN(progressDecimal) || progressDecimal < 0 || progressDecimal > 1) {{
                            console.log('服务器翻页进度数据无效，尝试加载本地翻页进度');
                            loadLocalPaginationProgress();
                            return;
                        }}

                        // 如果进度为0，也尝试加载本地进度
                        if (loadedProgress <= 0) {{
                            console.log('服务器翻页进度为0%，尝试加载本地翻页进度');
                            loadLocalPaginationProgress();
                            return;
                        }}
                        
                        // 服务器进度有效，应用进度
                        applyPaginationProgress(data, progressDecimal, loadedProgress);
                    }} else {{
                        console.log('翻页进度数据不完整或无效，尝试加载本地翻页进度');
                        loadLocalPaginationProgress();
                    }}
                }})
                .catch(err => {{
                    clearTimeout(serverTimeout);
                    console.log('加载翻页进度失败:', err);
                    console.log('尝试加载本地翻页进度');
                    loadLocalPaginationProgress();
                }});
        }}
        
        // 加载本地翻页进度
        function loadLocalPaginationProgress() {{
            console.log('开始加载本地翻页进度 [书籍ID:', BOOK_ID + ']');
            try {{
                // 从localStorage获取本地保存的进度
                const localProgressData = getLocalProgressData();
                if (localProgressData) {{
                    console.log('加载到本地翻页进度数据:', localProgressData);
                    
                    if (localProgressData && localProgressData.progress !== undefined && pages.length > 0) {{
                        const progressDecimal = parseFloat(localProgressData.progress);
                        const loadedProgress = progressDecimal * 100;
                        
                        // 验证本地进度是否有效
                        if (!isNaN(progressDecimal) && progressDecimal >= 0 && progressDecimal <= 1 && loadedProgress > 0) {{
                            // 使用本地进度
                            applyPaginationProgress(localProgressData, progressDecimal, loadedProgress);
                            console.log('已应用本地保存的翻页进度:', loadedProgress + '%', '[书籍ID:', BOOK_ID + ']');
                            return;
                        }}
                    }}
                }}
                console.log('没有找到本地翻页进度数据 [书籍ID:', BOOK_ID + ']');
            }} catch (e) {{
                console.log('加载本地翻页进度失败:', e);
            }}
        }}
        
        // 应用翻页进度（服务器或本地）
        function applyPaginationProgress(data, progressDecimal, loadedProgress) {{
            // 根据进度计算目标页码
            const targetPage = Math.min(Math.floor(progressDecimal * pages.length), pages.length - 1);
            
            console.log('解析翻页进度 - progressDecimal:', progressDecimal, 'loadedProgress:', loadedProgress + '%', 'targetPage:', targetPage);
            
            // 如果进度大于0，跳转到对应页面
            if (loadedProgress > 0 && targetPage > 0) {{
                // 延迟跳转，确保DOM完全渲染
                setTimeout(() => {{
                    showPage(targetPage);
                    console.log('已恢复翻页进度:', loadedProgress + '%', '跳转到第', targetPage + 1, '页');
                }}, 300);
            }} else {{
                console.log('翻页进度为0，从第一页开始');
            }}
        }}
        
        // 保存翻页模式下的进度
        async function savePaginationProgress(progress) {{
            console.log('开始保存翻页模式进度，SAVE_PROGRESS_URL:', SAVE_PROGRESS_URL);
            
            // 计算页面相关的进度信息
            const totalPages = pages.length;
            const currentPage = currentPageIndex + 1;
            
            // 估算总字数
            let totalWordCount = 0;
            if (window.cachedWordCount) {{
                totalWordCount = window.cachedWordCount;
            }} else {{
                // 从所有页面计算字数
                pages.forEach(page => {{
                    totalWordCount += page.textContent.replace(/\\s+/g, '').length;
                }});
                window.cachedWordCount = totalWordCount;
            }}
            
            // 估算已读字数（基于页数比例）
            const readWordCount = Math.floor(totalWordCount * (currentPage / totalPages));
            
            // 估算滚动位置（用于兼容）
            const estimatedScrollTop = (currentPageIndex / totalPages) * 10000; // 假设每10000px代表全书
            
            const data = {{
                progress: (progress / 100).toFixed(15), // 转换为小数(0-1)
                scrollTop: estimatedScrollTop,
                scrollHeight: 10000, // 固定高度用于兼容
                current_page: currentPage,
                total_pages: totalPages,
                word_count: readWordCount,
                timestamp: Date.now()
            }};
            
            console.log('翻页模式保存数据:', data);

            // 保存进度到本地localStorage作为备份（始终保存，不管是否启用同步）
            try {{
                setLocalProgressData(data);
                console.log('翻页进度已保存到本地存储 [书籍ID:', BOOK_ID + ']');
            }} catch (e) {{
                console.log('保存翻页进度到本地存储失败:', e);
            }}

            // 如果没有SAVE_PROGRESS_URL或进度同步已禁用，只保存到本地
            if (!SAVE_PROGRESS_URL) {{
                console.log('SAVE_PROGRESS_URL 为空，仅保存翻页进度到本地');
                return;
            }}
            
            // 检查进度同步设置
            if (!progressSyncEnabled) {{
                console.log('进度同步已禁用，仅保存翻页进度到本地');
                return;
            }}

            // 使用已缓存的后端状态，不在翻页保存路径上同步探测端口
            const backendOnline = (typeof isBackendOnline === 'undefined')
                ? !!SAVE_PROGRESS_URL : isBackendOnline;
            if (!backendOnline) {{
                console.log('后端离线，仅保存翻页进度到本地');
                updateBackendStatusDisplay();
                return;
            }}

            // 尝试保存到服务器
            console.log('发送翻页进度数据到服务器:', data);
            // 对BOOK_ID进行URL编码，避免非ASCII字符
            const encodedBookId = encodeURIComponent(PROGRESS_BOOK_KEY);
            fetch(SAVE_PROGRESS_URL, {{
                method: 'POST',
                headers: {{
                    'Content-Type': 'application/json',
                    'X-Book-ID': encodedBookId,
                    'X-API-Key': READER_SECRET
                }},
                body: JSON.stringify(data)
            }}).then(response => {{
                console.log('保存翻页进度响应状态:', response.status);
                if (response.ok) {{
                    isBackendOnline = true;
                    updateBackendStatusDisplay();
                    console.log('翻页进度已成功保存到服务器');
                }} else {{
                    console.log('服务器保存翻页进度失败，状态码:', response.status);
                    // 保存失败不等于后端离线（可能是密钥/回调/业务错误），以健康检查结果为准
                    checkBackendStatus().then(() => updateBackendStatusDisplay());
                }}
            }}).catch(err => {{
                console.log('保存翻页进度到服务器失败:', err);
                checkBackendStatus().then(() => updateBackendStatusDisplay());
            }});
        }}
        
        // 更新翻页模式的样式
        function updatePaginationStyles(settings) {{
            const paginationContainer = document.getElementById('paginationContainer');
            const pageContentEl = document.getElementById('pageContent');
            
            if (paginationContainer) {{
                paginationContainer.style.backgroundColor = settings.background;
                paginationContainer.style.color = settings.text;
                paginationContainer.style.fontFamily = settings.font_family;
                paginationContainer.style.fontSize = settings.font_size + 'px';
                paginationContainer.style.lineHeight = settings.line_height;
                paginationContainer.style.fontWeight = settings.font_weight;
                paginationContainer.style.fontStyle = settings.font_style;
                paginationContainer.style.textDecoration = settings.text_decoration;
                paginationContainer.style.letterSpacing = settings.letter_spacing + 'px';
                paginationContainer.style.wordSpacing = settings.word_spacing + 'px';
                paginationContainer.style.textAlign = settings.text_align;
            }}
            
            if (pageContent) {{
                pageContent.style.backgroundColor = settings.background;
                pageContent.style.color = settings.text;
                pageContent.style.fontFamily = settings.font_family;
                pageContent.style.fontSize = settings.font_size + 'px';
                pageContent.style.lineHeight = settings.line_height;
                pageContent.style.fontWeight = settings.font_weight;
                pageContent.style.fontStyle = settings.font_style;
                pageContent.style.textDecoration = settings.text_decoration;
                pageContent.style.letterSpacing = settings.letter_spacing + 'px';
                pageContent.style.wordSpacing = settings.word_spacing + 'px';
                pageContent.style.textAlign = settings.text_align;
                
                // 更新页面内容内部的所有元素样式
                updatePageContentElements(pageContent, settings);
            }}
        }}
        
        // 更新页面内容内部元素的样式
        function updatePageContentElements(pageContent, settings) {{
            // 更新标题样式
            const headers = pageContent.querySelectorAll('h1, h2, h3');
            headers.forEach(header => {{
                header.style.color = settings.title;
            }});
            
            // 更新段落样式
            const paragraphs = pageContent.querySelectorAll('p');
            paragraphs.forEach(p => {{
                p.style.color = settings.text;
                p.style.fontFamily = settings.font_family;
                p.style.fontSize = settings.font_size + 'px';
                p.style.lineHeight = settings.line_height;
                p.style.fontWeight = settings.font_weight;
                p.style.fontStyle = settings.font_style;
                p.style.textDecoration = settings.text_decoration;
                p.style.letterSpacing = settings.letter_spacing + 'px';
                p.style.wordSpacing = settings.word_spacing + 'px';
                p.style.textAlign = settings.text_align;
            }});
            
            // 更新所有文本元素
            const textElements = pageContent.querySelectorAll('div, span, article, section');
            textElements.forEach(element => {{
                if (!element.classList.contains('page-book-shadow') && 
                    !element.classList.contains('page-curve') && 
                    !element.classList.contains('page-thickness')) {{
                    element.style.color = settings.text;
                    element.style.fontFamily = settings.font_family;
                    element.style.fontSize = settings.font_size + 'px';
                    element.style.lineHeight = settings.line_height;
                    element.style.fontWeight = settings.font_weight;
                    element.style.fontStyle = settings.font_style;
                    element.style.textDecoration = settings.text_decoration;
                    element.style.letterSpacing = settings.letter_spacing + 'px';
                    element.style.wordSpacing = settings.word_spacing + 'px';
                    element.style.textAlign = settings.text_align;
                }}
            }});
        }}

        // 夜间模式切换
        let isNightMode = false;
        let previousTheme = 'light';
        
        function toggleNightMode() {{
            const toggle = document.getElementById('nightModeToggle');
            const icon = document.getElementById('nightModeIcon');
            const text = document.getElementById('nightModeText');
            
            isNightMode = !isNightMode;
            
            if (isNightMode) {{
                // 保存当前主题
                previousTheme = document.getElementById('themeSelect').value;
                
                // 切换到深色主题
                changeTheme('dark');
                
                // 更新UI
                toggle.classList.add('active');
                icon.textContent = '☀️';
                text.textContent = '日间模式';
                
                showNotification(t('browser_reader.night_mode_on'));
            }} else {{
                // 恢复之前的主题
                changeTheme(previousTheme);
                
                // 更新UI
                toggle.classList.remove('active');
                icon.textContent = '🌙';
                text.textContent = '夜间模式';
                
                showNotification(t('browser_reader.night_mode_off'));
            }}
        }}
        
        // 全屏模式
        function toggleFullscreen() {{
            if (!document.fullscreenElement) {{
                document.documentElement.requestFullscreen().then(() => {{
                    document.getElementById('fullscreenIndicator').classList.add('show');
                }}).catch(err => {{
                    showNotification('全屏模式不可用');
                }});
            }} else {{
                document.exitFullscreen();
            }}
        }}
        
        // 监听全屏变化事件
        document.addEventListener('fullscreenchange', () => {{
            const indicator = document.getElementById('fullscreenIndicator');
            if (document.fullscreenElement) {{
                indicator.classList.add('show');
            }} else {{
                indicator.classList.remove('show');
            }}
        }});

        // 专注模式
        let isFocusMode = false;
        let focusModeHiddenElements = [];
        
        function toggleFocusMode() {{
            isFocusMode = !isFocusMode;
            const toolbar = document.querySelector('.toolbar');
            const stats = document.querySelector('.reading-stats');
            const statsEnhanced = document.querySelector('.reading-stats-enhanced');
            const progress = document.querySelector('.progress-bar');
            const nightModeToggle = document.querySelector('.night-mode-toggle');
            const tocToggle = document.querySelector('.toc-toggle-btn');
            const bookmarkBtn = document.querySelector('.bookmark-btn');
            const autoScrollControls = document.querySelector('.auto-scroll-controls');
            const speechControls = document.querySelector('.speech-controls');
            const keyboardHint = document.querySelector('.keyboard-hint');
            const searchContainer = document.querySelector('.search-container');
            const tocContainer = document.querySelector('.toc-container');
            const fontSettingsPanel = document.querySelector('#fontSettingsPanel');
            const notesPanel = document.querySelector('#notesPanel');

            if (isFocusMode) {{
                // 记录当前显示状态并隐藏元素
                focusModeHiddenElements = [];
                
                const elementsToHide = [
                    toolbar, stats, statsEnhanced, progress, nightModeToggle, 
                    tocToggle, bookmarkBtn, autoScrollControls, speechControls, 
                    keyboardHint, searchContainer, tocContainer
                ];
                
                elementsToHide.forEach(element => {{
                    if (element && element.style.display !== 'none') {{
                        focusModeHiddenElements.push(element);
                        element.style.display = 'none';
                    }}
                }});
                
                // 隐藏面板
                if (fontSettingsPanel && fontSettingsPanel.style.display !== 'none') {{
                    focusModeHiddenElements.push(fontSettingsPanel);
                    fontSettingsPanel.style.display = 'none';
                }}
                
                if (notesPanel && notesPanel.style.display !== 'none') {{
                    focusModeHiddenElements.push(notesPanel);
                    notesPanel.style.display = 'none';
                }}
                
                // 退出高亮模式
                if (isHighlightMode) {{
                    toggleHighlightMode();
                }}
                
                // 停止自动滚动
                if (autoScrollInterval) {{
                    toggleAutoScroll();
                }}
                
                // 停止朗读
                if (isSpeaking) {{
                    stopSpeech();
                }}
                
                showNotification(t('browser_reader.focus_mode_on'));
            }} else {{
                // 恢复隐藏的元素
                focusModeHiddenElements.forEach(element => {{
                    if (element === toolbar) {{
                        element.style.display = 'flex';
                    }} else if (element === stats || element === statsEnhanced) {{
                        // 统计区域按当前状态恢复，避免大小面板同时显示
                        setStatsPanel(statsPanelVisible);
                    }} else {{
                        element.style.display = '';
                    }}
                }});
                
                focusModeHiddenElements = [];
                showNotification(t('browser_reader.focus_mode_off'));
            }}
        }}

        // 满屏阅读模式：让书籍内容占满整个网页宽度，仅保留几像素左右边距
        let isFullWidthReading = false;
        function toggleFullWidthReading() {{
            isFullWidthReading = !isFullWidthReading;
            if (isFullWidthReading) {{
                document.body.classList.add('full-width-reading');
                showNotification(t('browser_reader.full_width_reading_on'));
            }} else {{
                document.body.classList.remove('full-width-reading');
                showNotification(t('browser_reader.full_width_reading_off'));
            }}
        }}

        // 增强的自动滚动
        let autoScrollInterval = null;
        let autoScrollSpeed = 1;
        let autoScrollPanelVisible = false;
        
        function toggleAutoScroll() {{
            const controls = document.getElementById('autoScrollControls');
            const toggleBtn = document.getElementById('autoScrollToggleBtn');
            
            if (autoScrollInterval) {{
                // 停止自动滚动
                clearInterval(autoScrollInterval);
                autoScrollInterval = null;
                toggleBtn.textContent = '开始滚动';
                toggleBtn.classList.remove('active');
                showNotification('自动滚动已停止');
            }} else {{
                // 开始自动滚动
                autoScrollPanelVisible = true;
                controls.classList.add('show');
                
                autoScrollInterval = setInterval(() => {{
                    window.scrollBy(0, autoScrollSpeed);
                    updateProgress();
                    updateEnhancedReadingStats();
                }}, 100);
                
                toggleBtn.textContent = '停止滚动';
                toggleBtn.classList.add('active');
                showNotification('自动滚动已开启，速度: ' + autoScrollSpeed);
            }}
        }}
        
        function increaseScrollSpeed() {{
            if (autoScrollSpeed < 10) {{
                autoScrollSpeed += 0.5;
                updateScrollSpeedDisplay();
            }}
        }}
        
        function decreaseScrollSpeed() {{
            if (autoScrollSpeed > 0.5) {{
                autoScrollSpeed -= 0.5;
                updateScrollSpeedDisplay();
            }}
        }}
        
        function setScrollSpeed(value) {{
            autoScrollSpeed = parseFloat(value);
            updateScrollSpeedDisplay();
        }}
        
        function updateScrollSpeedDisplay() {{
            document.getElementById('scrollSpeedDisplay').textContent = autoScrollSpeed;
            document.getElementById('scrollSpeedSlider').value = autoScrollSpeed;
        }}
        
        function resetAutoScroll() {{
            autoScrollSpeed = 1;
            updateScrollSpeedDisplay();
            
            if (autoScrollInterval) {{
                toggleAutoScroll();
            }}
            
            showNotification('自动滚动已重置');
        }}
        
        function toggleAutoScrollPanel() {{
            const controls = document.getElementById('autoScrollControls');
            autoScrollPanelVisible = !autoScrollPanelVisible;
            
            if (autoScrollPanelVisible) {{
                controls.classList.add('show');
            }} else {{
                controls.classList.remove('show');
            }}
        }}

        // 增强的文字朗读
        let isSpeaking = false;
        let speechSynthesis = window.speechSynthesis;
        let currentUtterance = null;
        let speechPanelVisible = false;
        let voices = [];
        let selectedVoice = null;
        let speechRate = 1.0;
        let speechPitch = 1.0;
        let currentParagraphIndex = 0;
        let paragraphs = [];
        
        // 初始化语音
        function initSpeech() {{
            // 加载语音列表
            function loadVoices() {{
                voices = speechSynthesis.getVoices();
                const voiceSelect = document.getElementById('voiceSelect');
                voiceSelect.innerHTML = '<option value="">选择语音</option>';
                
                // 优先显示中文语音
                const chineseVoices = voices.filter(voice => voice.lang.includes('zh'));
                const otherVoices = voices.filter(voice => !voice.lang.includes('zh'));
                
                [...chineseVoices, ...otherVoices].forEach((voice, index) => {{
                    const option = document.createElement('option');
                    option.value = index;
                    option.textContent = voice.name + ' (' + voice.lang + ')';
                    if (voice.default) {{
                        option.textContent += ' [默认]';
                    }}
                    voiceSelect.appendChild(option);
                }});
                
                // 默认选择第一个中文语音
                if (chineseVoices.length > 0) {{
                    const firstChineseIndex = voices.indexOf(chineseVoices[0]);
                    voiceSelect.value = firstChineseIndex;
                    selectedVoice = chineseVoices[0];
                }}
            }}
            
            loadVoices();
            if (speechSynthesis.onvoiceschanged !== undefined) {{
                speechSynthesis.onvoiceschanged = loadVoices;
            }}
        }}
        
        function toggleSpeech() {{
            const controls = document.getElementById('speechControls');
            
            // 切换控制面板显示状态
            speechPanelVisible = !speechPanelVisible;
            
            if (speechPanelVisible) {{
                controls.classList.add('show');
                if (voices.length === 0) {{
                    initSpeech();
                }}
            }} else {{
                controls.classList.remove('show');
            }}
        }}
        
        function toggleSpeechPlayback() {{
            const playbackBtn = document.getElementById('speechPlaybackBtn');
            const statusDisplay = document.getElementById('speechStatus');
            
            if (isSpeaking) {{
                stopSpeech();
            }} else {{
                startSpeech();
            }}
        }}
        
        function startSpeech() {{
            const selectedText = window.getSelection().toString();
            const playbackBtn = document.getElementById('speechPlaybackBtn');
            const statusDisplay = document.getElementById('speechStatus');
            
            if (selectedText) {{
                // 朗读选中文本
                speakText(selectedText);
            }} else {{
                // 朗读书籍内容
                paragraphs = Array.from(document.querySelectorAll('#content p, #content div, #content h1, #content h2, #content h3'));
                if (paragraphs.length === 0) {{
                    showNotification('没有可朗读的内容');
                    return;
                }}
                
                // 找到当前可见的段落
                const scrollPos = window.scrollY + 100;
                currentParagraphIndex = 0;
                
                for (let i = 0; i < paragraphs.length; i++) {{
                    if (paragraphs[i].offsetTop >= scrollPos) {{
                        currentParagraphIndex = i;
                        break;
                    }}
                }}
                
                speakCurrentParagraph();
            }}
            
            if (playbackBtn) {{
                playbackBtn.textContent = '停止朗读';
                playbackBtn.classList.add('active');
            }}
            
            if (statusDisplay) {{
                statusDisplay.textContent = '正在朗读';
            }}
        }}
        
        function stopSpeech() {{
            speechSynthesis.cancel();
            isSpeaking = false;
            
            const playbackBtn = document.getElementById('speechPlaybackBtn');
            const statusDisplay = document.getElementById('speechStatus');
            
            if (playbackBtn) {{
                playbackBtn.textContent = typeof t === 'function' ? t('browser_reader.speech_start') : '开始朗读';
                playbackBtn.classList.remove('active');
            }}
            
            if (statusDisplay) {{
                statusDisplay.textContent = '已停止';
            }}
            
            showNotification('朗读已停止');
        }}
        
        function speakCurrentParagraph() {{
            if (currentParagraphIndex >= paragraphs.length) {{
                stopSpeech();
                showNotification('朗读完成');
                return;
            }}
            
            const paragraph = paragraphs[currentParagraphIndex];
            const text = paragraph.textContent.trim();
            
            if (!text) {{
                currentParagraphIndex++;
                speakCurrentParagraph();
                return;
            }}
            
            // 滚动到当前段落
            paragraph.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
            
            // 更新状态
            const statusDisplay = document.getElementById('speechStatus');
            statusDisplay.textContent = '段落 ' + (currentParagraphIndex + 1) + '/' + paragraphs.length;
            
            speakText(text, () => {{
                currentParagraphIndex++;
                setTimeout(speakCurrentParagraph, 500);
            }});
        }}
        
        function speakText(text, onEnd) {{
            speechSynthesis.cancel();
            currentUtterance = new SpeechSynthesisUtterance(text);
            
            // 设置语音参数
            if (selectedVoice) {{
                currentUtterance.voice = selectedVoice;
            }}
            currentUtterance.rate = speechRate;
            currentUtterance.pitch = speechPitch;
            currentUtterance.lang = 'zh-CN';
            currentUtterance.volume = 1.0;

            currentUtterance.onend = () => {{
                isSpeaking = false;
                const playbackBtn = document.getElementById('speechPlaybackBtn');
                const statusDisplay = document.getElementById('speechStatus');
                
                if (playbackBtn) {{
                    playbackBtn.textContent = typeof t === 'function' ? t('browser_reader.speech_start') : '开始朗读';
                    playbackBtn.classList.remove('active');
                }}
                
                if (statusDisplay) {{
                    statusDisplay.textContent = '已停止';
                }}
                
                if (onEnd) {{
                    onEnd();
                }}
            }};

            currentUtterance.onerror = (event) => {{
                isSpeaking = false;
                const playbackBtn = document.getElementById('speechPlaybackBtn');
                const statusDisplay = document.getElementById('speechStatus');
                
                if (playbackBtn) {{
                    playbackBtn.textContent = typeof t === 'function' ? t('browser_reader.speech_start') : '开始朗读';
                    playbackBtn.classList.remove('active');
                }}
                
                if (statusDisplay) {{
                    statusDisplay.textContent = '朗读出错';
                }}
                
                showNotification('朗读出错: ' + event.error);
            }};

            speechSynthesis.speak(currentUtterance);
            isSpeaking = true;
        }}
        
        function changeVoice(voiceIndex) {{
            if (voiceIndex === '') {{
                selectedVoice = null;
            }} else {{
                selectedVoice = voices[parseInt(voiceIndex)];
            }}
        }}
        
        function changeSpeechRate(rate) {{
            speechRate = parseFloat(rate);
        }}
        
        function changeSpeechPitch(pitch) {{
            speechPitch = parseFloat(pitch);
        }}

        // 增强的阅读统计
        let readingStartTime = Date.now();
        let sessionStartTime = Date.now();
        let totalReadingTime = parseInt(localStorage.getItem('totalReadingTime') || '0');
        let statsPanelVisible = false;

        // 统一格式化阅读时长：超过 24 小时显示“天”，否则按小时/分/秒显示
        function formatReadingDuration(seconds) {{
            const totalSeconds = Math.max(0, Math.floor(Number(seconds) || 0));
            const days = Math.floor(totalSeconds / 86400);
            const hours = Math.floor((totalSeconds % 86400) / 3600);
            const minutes = Math.floor((totalSeconds % 3600) / 60);
            const secs = totalSeconds % 60;

            const parts = [];
            if (days > 0) {{
                parts.push(days + ' 天');
                parts.push(String(hours).padStart(2, '0') + ' 小时');
                parts.push(String(minutes).padStart(2, '0') + ' 分');
            }} else if (hours > 0) {{
                parts.push(String(hours).padStart(2, '0') + ' 小时');
                parts.push(String(minutes).padStart(2, '0') + ' 分');
            }} else if (minutes > 0) {{
                parts.push(String(minutes).padStart(2, '0') + ' 分');
            }}
            parts.push(String(secs).padStart(2, '0') + ' 秒');
            return parts.join(' ');
        }}
        
        // 切换统计面板：showEnhanced=true 显示大面板，false 显示小面板
        function setStatsPanel(showEnhanced) {{
            const panel = document.getElementById('readingStatsEnhanced');
            const small_panel = document.getElementById('readingStats');
            if (!panel || !small_panel) return;

            statsPanelVisible = !!showEnhanced;

            // 清除内联 display（专注模式可能设置过），统一由 class 控制显隐
            panel.style.display = '';
            small_panel.style.display = '';

            if (statsPanelVisible) {{
                panel.classList.add('show');
                panel.classList.remove('hide');
                small_panel.classList.remove('show');
                small_panel.classList.add('hide');
                updateEnhancedReadingStats();
            }} else {{
                panel.classList.remove('show');
                panel.classList.add('hide');
                small_panel.classList.remove('hide');
                small_panel.classList.add('show');
            }}
        }}

        function toggleReadingStats() {{
            setStatsPanel(!statsPanelVisible);
        }}

        // 点击统计区域本身切换大/小面板
        function initStatsPanelClickToggle() {{
            const smallPanel = document.getElementById('readingStats');
            const bigPanel = document.getElementById('readingStatsEnhanced');

            if (smallPanel) {{
                smallPanel.addEventListener('click', function (e) {{
                    if (typeof isFocusMode !== 'undefined' && isFocusMode) return;
                    e.stopPropagation();
                    setStatsPanel(true);
                }});
            }}

            if (bigPanel) {{
                bigPanel.addEventListener('click', function (e) {{
                    if (typeof isFocusMode !== 'undefined' && isFocusMode) return;
                    e.stopPropagation();
                    setStatsPanel(false);
                }});
            }}
        }}

        // 绑定统计区域点击切换事件
        initStatsPanelClickToggle();
        
        function updateEnhancedReadingStats() {{
            if (!statsPanelVisible) return;
            
            const currentTime = Date.now();
            const sessionElapsed = Math.floor((currentTime - sessionStartTime) / 1000);
            const totalElapsed = totalReadingTime + sessionElapsed;
            
            // 更新时间显示
            document.getElementById('totalReadingTime').textContent = formatReadingDuration(totalElapsed);
            document.getElementById('sessionReadingTime').textContent = formatReadingDuration(sessionElapsed);
            
            // 计算进度
            const scrollTop = window.scrollY;
            const scrollHeight = document.documentElement.scrollHeight;
            const clientHeight = window.innerHeight;
            const scrollableHeight = Math.max(scrollHeight - clientHeight, 1);
            const progress = Math.min(100, Math.max(0, (scrollTop / scrollableHeight) * 100));
            
            document.getElementById('readingProgress').textContent = progress.toFixed(1) + '%';
            
            // 计算总字数和已读字数
            const content = document.getElementById('content');
            if (content) {{
                const totalWords = content.textContent.replace(/\\s+/g, '').length;
                const readWords = Math.floor(totalWords * (progress / 100));
                
                document.getElementById('totalWordCount').textContent = readWords.toLocaleString();
                
                // 计算平均阅读速度
                let avgSpeed = 0;
                if (sessionElapsed > 0) {{
                    avgSpeed = Math.round(readWords / (sessionElapsed / 60));
                    document.getElementById('avgReadingSpeed').textContent = avgSpeed.toLocaleString() + ' 字/分';
                }}
                
                // 估算剩余时间
                if (avgSpeed > 0) {{
                    const remainingWords = totalWords - readWords;
                    const estimatedMinutes = Math.ceil(remainingWords / avgSpeed);
                    document.getElementById('estimatedTimeLeft').textContent = formatReadingDuration(estimatedMinutes * 60);
                }}
            }}
        }}
        
        // 阅读时间统计统一由下方 updateReadingStats 每秒更新，这里不再重复定义或定时刷新

        
        // 更新进度条
        function updateProgress() {{
            const scrollTop = window.scrollY;
            // 使用 document.documentElement.scrollHeight 更准确
            const scrollHeight = document.documentElement.scrollHeight || document.body.scrollHeight;
            const clientHeight = window.innerHeight;

            // 修复进度计算，确保分母不为零且进度不超过100%
            const scrollableHeight = Math.max(scrollHeight - clientHeight, 1);
            let progress = (scrollTop / scrollableHeight) * 100;
            progress = Math.min(100, Math.max(0, progress));

            // 详细日志
            console.log('updateProgress - scrollTop:', scrollTop, 'scrollHeight:', scrollHeight, 'clientHeight:', clientHeight, 'scrollableHeight:', scrollableHeight, 'calculated progress:', progress);

            document.getElementById('progressFill').style.width = progress + '%';
            document.getElementById('progressInfo').textContent = '进度: ' + progress.toFixed(1) + '%' + getBackendStatusText();

            // 触发自动保存进度
            triggerProgressSave(progress);
        }}

        // 更新左下角"后端端口"指示徽标（端口变化/离线时自动刷新）
        function updateBackendPortBadge() {{
            const badge = document.getElementById('backendPortBadge');
            if (!badge) return;
            let port = '';
            try {{
                const u = SAVE_PROGRESS_URL || LOAD_PROGRESS_URL;
                if (u) port = (new URL(u)).port || '';
            }} catch (e) {{}}
            if (isBackendOnline && port) {{
                badge.textContent = '后端 :' + port;
                badge.className = 'backend-port-badge online';
                badge.title = '当前连接的后端: ' + (SAVE_PROGRESS_URL || LOAD_PROGRESS_URL || '');
            }} else {{
                badge.textContent = '后端 离线';
                badge.className = 'backend-port-badge offline';
                badge.title = '未连接到阅读器后端（每30秒自动重试/扫描）';
            }}
        }}

        // 更新后端状态显示
        function updateBackendStatusDisplay() {{
            const progressInfo = document.getElementById('progressInfo');
            if (progressInfo) {{
                const currentText = progressInfo.textContent.replace(/（后端离线）|（后端在线）/, '').trim();
                progressInfo.textContent = currentText + getBackendStatusText();
            }}
            updateBackendPortBadge();
        }}
        
        // 触发进度保存（防抖）
        function triggerProgressSave(progress) {{
            // 页面加载冷却期间不保存,避免恢复进度时触发错误保存
            const elapsedTime = Date.now() - pageLoadStartTime;
            if (elapsedTime < pageLoadCooldown) {{
                console.log('页面加载冷却期间,跳过自动保存:', Math.round(elapsedTime / 1000), 's/', Math.round(pageLoadCooldown / 1000), 's');
                return;
            }}

            if (saveProgressTimer) {{
                clearTimeout(saveProgressTimer);
            }}

            saveProgressTimer = setTimeout(() => {{
                saveProgress(progress);
            }}, saveProgressInterval);
        }}
        
        // P6.4：后端离线或网络失败时把进度写入共享待传队列，不再静默丢弃
        function queueOfflineProgress(data) {{
            const q = window.BRSyncQueue;
            if (!q || !SAVE_PROGRESS_URL) return;
            try {{
                q.enqueueRequest('progress', PROGRESS_BOOK_KEY, SAVE_PROGRESS_URL,
                    {{'Content-Type': 'application/json', 'X-Book-ID': encodeURIComponent(PROGRESS_BOOK_KEY), 'X-API-Key': READER_SECRET}},
                    data);
                q.notify('已本地保存，待同步');
            }} catch (e) {{
                console.error('写入待传队列失败:', e);
            }}
        }}

        // 保存进度到服务器
        async function saveProgress(progress) {{
            console.log('开始保存进度，SAVE_PROGRESS_URL:', SAVE_PROGRESS_URL);
            
            const scrollTop = window.scrollY;
            // 使用 document.documentElement.scrollHeight 更准确
            const scrollHeight = document.documentElement.scrollHeight || document.body.scrollHeight;
            const clientHeight = window.innerHeight;
            const scrollableHeight = Math.max(scrollHeight - clientHeight, 1);

            // 验证进度值
            const progressString = progress.toFixed(2);
            const progressNumber = parseFloat(progressString);
            console.log('保存进度验证:');
            console.log('  - 原始 progress(百分比):', progress, typeof progress);
            console.log('  - 字符串化 progress:', progressString, typeof progressString);
            console.log('  - 数值化 progress:', progressNumber, typeof progressNumber);
            console.log('  - scrollTop:', scrollTop, 'px');
            console.log('  - scrollHeight:', scrollHeight, 'px');
            console.log('  - clientHeight:', clientHeight, 'px');
            console.log('  - scrollableHeight:', scrollableHeight, 'px');
            console.log('  - 重新计算的 progress:', ((scrollTop / scrollableHeight) * 100).toFixed(2));

            // 将百分比(0-100)转换为小数(0-1)保存到数据库
            // 使用高精度(15位小数)以匹配终端阅读器的精度
            const progressDecimal = progress / 100;
            const progressDecimalString = progressDecimal.toFixed(15);

            // 计算页数（假设每页1000px）
            const estimatedPageHeight = 1000;
            const total_pages = Math.max(1, Math.floor(scrollHeight / estimatedPageHeight));
            const current_page = Math.min(total_pages, Math.floor(progressDecimal * total_pages));

            // 计算字数（缓存，避免每次都计算）
            if (!window.cachedWordCount) {{
                const content = document.getElementById('content');
                if (content) {{
                    window.cachedWordCount = content.textContent.replace(/\\s+/g, '').length;
                }}
            }}
            const word_count = window.cachedWordCount || 0;

            const data = {{
                progress: progressDecimalString,
                scrollTop: scrollTop,
                scrollHeight: scrollHeight,
                current_page: current_page,
                total_pages: total_pages,
                word_count: word_count,
                timestamp: Date.now()
            }};
            console.log('最终保存数据(小数):', data);

            // 缓存保存的值(使用小数)
            cachedProgress = progressDecimal;
            cachedScrollTop = scrollTop;
            cachedScrollHeight = scrollHeight;
            console.log('缓存进度值(小数):', cachedProgress);

            // 保存进度到本地localStorage作为备份（始终保存，不管是否启用同步）
            try {{
                setLocalProgressData(data);
                console.log('进度已保存到本地存储 [书籍ID:', BOOK_ID + ']');
            }} catch (e) {{
                console.log('保存进度到本地存储失败:', e);
            }}

            // 如果没有SAVE_PROGRESS_URL或进度同步已禁用，只保存到本地
            if (!SAVE_PROGRESS_URL) {{
                console.log('SAVE_PROGRESS_URL 为空，仅保存到本地');
                return;
            }}
            
            // 检查进度同步设置
            if (!progressSyncEnabled) {{
                console.log('进度同步已禁用，仅保存到本地');
                return;
            }}

            // 使用已缓存的后端状态，不在保存路径上同步探测端口。
            // 完整探测（含故障转移扫描）由定时任务与请求失败回调负责，避免滚动时卡顿。
            const backendOnline = (typeof isBackendOnline === 'undefined')
                ? !!SAVE_PROGRESS_URL : isBackendOnline;
            if (!backendOnline) {{
                console.log('后端离线，写入待传队列');
                updateBackendStatusDisplay();
                queueOfflineProgress(data);
                return;
            }}

            // 尝试保存到服务器
            console.log('发送进度数据到服务器:', data);
            // 对BOOK_ID进行URL编码，避免非ASCII字符
            const encodedBookId = encodeURIComponent(PROGRESS_BOOK_KEY);
            fetch(SAVE_PROGRESS_URL, {{
                method: 'POST',
                headers: {{
                    'Content-Type': 'application/json',
                    'X-Book-ID': encodedBookId,
                    'X-API-Key': READER_SECRET
                }},
                body: JSON.stringify(data)
            }}).then(response => {{
                console.log('保存进度响应状态:', response.status);
                if (response.ok) {{
                    isBackendOnline = true;
                    updateBackendStatusDisplay();
                    console.log('进度已成功保存到服务器');
                }} else {{
                    console.log('服务器保存进度失败，状态码:', response.status);
                    // 保存失败不等于后端离线（可能是密钥/回调/业务错误），以健康检查结果为准
                    checkBackendStatus().then(() => updateBackendStatusDisplay());
                }}
            }}).catch(err => {{
                console.error('保存进度到服务器失败:', err);
                console.error('错误详情:', err.message, err.stack);
                checkBackendStatus().then(() => updateBackendStatusDisplay());
                // 网络异常时同样入队，避免断网瞬间的进度丢失
                queueOfflineProgress(data);
                // 显示错误通知
                if (typeof showNotification === 'function') {{
                    showNotification('保存进度失败: ' + err.message);
                }}
            }});
        }}
        
        // 从服务器加载进度
        function loadProgress() {{
            console.log('开始加载进度，LOAD_PROGRESS_URL:', LOAD_PROGRESS_URL);
            
            // 使用新的进度加载函数
            if (INITIAL_PROGRESS !== null && INITIAL_PROGRESS > 0 && !window.hasLoadedInitialProgress) {{
                loadBookProgress();
                return;
            }}
            
            if (!LOAD_PROGRESS_URL) {{
                console.log('LOAD_PROGRESS_URL 为空，尝试加载本地进度');
                loadLocalProgress();
                return;
            }}

            // 设置超时，如果服务器响应太慢则使用本地进度
            const serverTimeout = setTimeout(() => {{
                console.log('服务器响应超时，尝试加载本地进度');
                loadLocalProgress();
            }}, 3000); // 3秒超时

            fetch(`${{LOAD_PROGRESS_URL}}?book_id=${{PROGRESS_BOOK_KEY}}`, {{
                method: 'GET',
                headers: {{ 'X-API-Key': READER_SECRET || '' }}
            }})
                .then(response => {{
                    clearTimeout(serverTimeout);
                    console.log('服务器响应状态:', response.status);
                    if (!response.ok) {{
                        throw new Error('服务器响应错误: ' + response.status);
                    }}
                    return response.json();
                }})
                .then(data => {{
                    console.log('加载到的进度数据(小数):', data);
                    if (data && data.progress !== undefined) {{
                        // 从数据库加载的是小数(0-1),转换为百分比(0-100)
                        const progressDecimal = parseFloat(data.progress);
                        const progress = progressDecimal * 100;  // 转换为百分比

                        // 验证进度是否有效
                        if (isNaN(progressDecimal) || progressDecimal < 0 || progressDecimal > 1) {{
                            console.log('服务器进度数据无效，尝试加载本地进度');
                            loadLocalProgress();
                            return;
                        }}

                        // 如果进度为0，也尝试加载本地进度
                        if (progress <= 0) {{
                            console.log('服务器进度为0%，尝试加载本地进度');
                            loadLocalProgress();
                            return;
                        }}

                        // 服务器进度有效，使用服务器进度
                        applyServerProgress(data, progressDecimal, progress);
                    }} else {{
                        console.log('进度数据不完整或无效，尝试加载本地进度');
                        loadLocalProgress();
                    }}
                }})
                .catch(err => {{
                    clearTimeout(serverTimeout);
                    console.log('加载进度失败:', err);
                    console.log('尝试加载本地进度');
                    loadLocalProgress();
                }});
        }}
        
        // 加载本地进度
        function loadLocalProgress() {{
            console.log('开始加载本地进度 [书籍ID:', BOOK_ID + ']');
            try {{
                // 从localStorage获取本地保存的进度
                const localProgressData = getLocalProgressData();
                if (localProgressData) {{
                    console.log('加载到本地进度数据:', localProgressData);
                    
                    if (localProgressData && localProgressData.progress !== undefined) {{
                        const progressDecimal = parseFloat(localProgressData.progress);
                        const progress = progressDecimal * 100;
                        
                        console.log('解析本地进度 - progressDecimal:', progressDecimal, 'progress:', progress + '%');
                        
                        // 验证本地进度是否有效
                        if (!isNaN(progressDecimal) && progressDecimal >= 0 && progressDecimal <= 1 && progress > 0) {{
                            // 使用本地进度
                            applyServerProgress(localProgressData, progressDecimal, progress);
                            console.log('✅ 已应用本地保存的阅读进度:', progress.toFixed(2) + '%', '[书籍ID:', BOOK_ID + ']');
                            showNotification('已恢复上次阅读位置: ' + progress.toFixed(1) + '%');
                            return;
                        }} else if (progress <= 0) {{
                            console.log('📍 阅读进度为 0%，滚动到顶部 [书籍ID:', BOOK_ID + ']');
                            // 进度为0，滚动到顶部
                            window.scrollTo({{ top: 0, behavior: 'smooth' }});
                            return;
                        }}
                    }}
                }}
                console.log('❌ 没有找到本地进度数据 [书籍ID:', BOOK_ID + ']');
                console.log('📍 滚动到顶部 [书籍ID:', BOOK_ID + ']');
                // 没有进度数据，滚动到顶部
                window.scrollTo({{ top: 0, behavior: 'smooth' }});
            }} catch (e) {{
                console.log('❌ 加载本地进度失败:', e);
                console.log('📍 滚动到顶部 [书籍ID:', BOOK_ID + ']');
                // 出错时滚动到顶部
                window.scrollTo({{ top: 0, behavior: 'smooth' }});
            }}
        }}
        
        // 应用进度（服务器或本地）
        function applyServerProgress(data, progressDecimal, progress) {{
            // 尝试获取保存的滚动位置
            let scrollTop = parseInt(data.scrollTop || 0);
            let savedScrollHeight = parseInt(data.scrollHeight || 0);

            // 如果没有保存的滚动位置但有进度,根据进度计算滚动位置
            if (scrollTop === 0 && progress > 0) {{
                const actualScrollHeight = document.documentElement.scrollHeight || document.body.scrollHeight;
                const clientHeight = window.innerHeight;
                const scrollableHeight = Math.max(actualScrollHeight - clientHeight, 1);
                scrollTop = Math.round((progressDecimal) * scrollableHeight);
                console.log('根据进度计算滚动位置:', scrollTop + 'px', '可滚动高度:', scrollableHeight + 'px');
            }}

            console.log('解析进度 - progressDecimal:', progressDecimal, 'progress:', progress + '%', 'scrollTop:', scrollTop + 'px', 'savedScrollHeight:', savedScrollHeight + 'px');
            console.log('当前文档实际高度:', (document.documentElement.scrollHeight || document.body.scrollHeight) + 'px');

            // 检查 scrollTop 是否合理（不应超过文档实际高度太多）
            const actualScrollHeight = document.documentElement.scrollHeight || document.body.scrollHeight;
            const maxScrollTop = Math.max(actualScrollHeight - window.innerHeight, 0);
            const safeScrollTop = Math.min(scrollTop, maxScrollTop);

            console.log('安全滚动位置 - maxScrollTop:', maxScrollTop + 'px', 'safeScrollTop:', safeScrollTop + 'px');

            // 只有当进度大于 0 且滚动位置大于 0 时才滚动
            if (progress > 0 && safeScrollTop > 0) {{
                // 延迟滚动，确保 DOM 完全渲染
                setTimeout(() => {{
                    window.scrollTo({{ top: safeScrollTop, behavior: 'smooth' }});

                    // 验证滚动是否成功
                    setTimeout(() => {{
                        const currentScroll = window.scrollY;
                        console.log('当前滚动位置:', currentScroll + 'px, 期望位置:', safeScrollTop + 'px');

                        // 如果滚动位置差异很大，尝试直接设置
                        if (Math.abs(currentScroll - safeScrollTop) > 100) {{
                            console.log('平滑滚动可能失败，尝试直接设置滚动位置');
                            window.scrollTo(0, safeScrollTop);
                        }}
                    }}, 100);
                }}, 300);

                console.log('已恢复阅读进度:', progress + '%');
            }} else {{
                console.log('进度为 0 或滚动位置为 0，不恢复阅读位置');
            }}
        }}
        
        // 保存设置到localStorage
        function saveSettings() {{
            localStorage.setItem('readerSettings', JSON.stringify(currentSettings));
        }}
        
        // 缩略图导航功能
        let isMinimapVisible = true;
        let minimapScale = 0.15;
        let minimapContent = null;
        let minimapViewport = null;
        let minimapContainer = null;
        let isDragging = false;
        let dragStartY = 0;
        let dragStartScrollTop = 0;
        let minimapUpdateTimer = null;
        let viewportUpdateTimer = null;
        let lastContentUpdate = 0;
        let isUpdating = false;

        // 防抖函数
        function debounce(func, wait) {{
            let timeout;
            return function executedFunction(...args) {{
                const later = () => {{
                    clearTimeout(timeout);
                    func(...args);
                }};
                clearTimeout(timeout);
                timeout = setTimeout(later, wait);
            }};
        }}

        // 节流函数
        function throttle(func, limit) {{
            let inThrottle;
            return function() {{
                const args = arguments;
                const context = this;
                if (!inThrottle) {{
                    func.apply(context, args);
                    inThrottle = true;
                    setTimeout(() => inThrottle = false, limit);
                }}
            }}
        }}

        // 初始化缩略图导航
        function initMinimap() {{
            minimapContainer = document.getElementById('minimapContainer');
            minimapContent = document.getElementById('minimapContent');
            minimapViewport = document.getElementById('minimapViewport');
            
            if (!minimapContainer || !minimapContent || !minimapViewport) {{
                console.error('缩略图导航元素未找到');
                return;
            }}

            // 设置初始状态
            const savedState = localStorage.getItem('minimapVisible');
            const toolbarBtn = document.getElementById('minimapToolbarBtn');
            
            if (savedState === 'false') {{
                isMinimapVisible = false;
                minimapContainer.classList.add('hidden');
                document.getElementById('minimapToggle').classList.remove('active');
                if (toolbarBtn) {{
                    toolbarBtn.classList.remove('active');
                    toolbarBtn.textContent = '缩略图';
                }}
            }} else {{
                document.getElementById('minimapToggle').classList.add('active');
                if (toolbarBtn) {{
                    toolbarBtn.classList.add('active');
                    toolbarBtn.textContent = '隐藏缩略图';
                }}
            }}

            // 使用节流的滚动事件监听
            window.addEventListener('scroll', throttle(updateMinimapViewport, 50));
            
            // 使用防抖的窗口大小变化监听
            window.addEventListener('resize', debounce(updateMinimap, 300));
            
            // 只监听内容区域的变化，而不是整个文档
            const content = document.getElementById('content');
            if (content) {{
                const observer = new MutationObserver(debounce(() => {{
                    const now = Date.now();
                    // 限制更新频率，至少间隔1秒
                    if (now - lastContentUpdate > 1000 && !isUpdating) {{
                        lastContentUpdate = now;
                        updateMinimap();
                    }}
                }}, 500));
                
                observer.observe(content, {{
                    childList: true,
                    subtree: false,  // 不监听子树，减少事件
                    attributes: false,  // 不监听属性变化
                    characterData: false  // 不监听文本变化
                }});
            }}

            // 添加拖拽功能
            minimapContainer.addEventListener('mousedown', startMinimapDrag);
            document.addEventListener('mousemove', handleMinimapDrag);
            document.addEventListener('mouseup', endMinimapDrag);

            // 初始化缩略图
            setTimeout(updateMinimap, 1000);
        }}

        // 更新缩略图内容
        function updateMinimap() {{
            if (!minimapContent || !minimapContainer || isUpdating) return;

            const content = document.getElementById('content');
            if (!content) return;

            isUpdating = true;
            
            try {{
                // 限制内容长度，避免内存问题
                const contentText = content.textContent || '';
                if (contentText.length > 100000) {{
                    console.warn('内容过长，缩略图功能可能受到影响');
                    minimapContent.innerHTML = '<div class="minimap-content-inner"><div style="color: #666; font-size: 10px; padding: 10px;">内容过长，缩略图已禁用</div></div>';
                    return;
                }}

                // 克隆内容到缩略图
                const clonedContent = content.cloneNode(false);  // 只克隆节点，不克隆子节点
                
                // 清除之前的缩略图内容
                minimapContent.innerHTML = '';
                
                // 重新添加视口元素
                const viewport = document.createElement('div');
                viewport.className = 'minimap-viewport';
                viewport.id = 'minimapViewport';
                minimapContent.appendChild(viewport);
                minimapViewport = viewport;

                // 创建内容容器
                const contentContainer = document.createElement('div');
                contentContainer.className = 'minimap-content-inner';

                // 创建简化的内容表示
                const simplifiedContent = document.createElement('div');
                simplifiedContent.style.width = '800px';
                simplifiedContent.style.transform = 'scale(0.15)';
                simplifiedContent.style.transformOrigin = 'top left';
                simplifiedContent.style.pointerEvents = 'none';
                simplifiedContent.style.opacity = '0.9';
                simplifiedContent.style.fontSize = '2px';
                simplifiedContent.style.lineHeight = '1.2';
                simplifiedContent.style.color = '#333';
                simplifiedContent.style.background = 'rgba(255, 255, 255, 0.8)';
                simplifiedContent.style.borderRadius = '2px';

                // 只复制主要结构（标题）
                const headers = content.querySelectorAll('h1, h2, h3');
                headers.forEach(header => {{
                    const headerClone = document.createElement('div');
                    const fontSize = header.tagName === 'H1' ? '3' : header.tagName === 'H2' ? '2.5' : '2';
                    headerClone.style.margin = '2px 0';
                    headerClone.style.fontSize = fontSize + 'px';
                    headerClone.style.fontWeight = 'bold';
                    headerClone.style.color = 'inherit';
                    headerClone.textContent = header.textContent.substring(0, 50) + (header.textContent.length > 50 ? '...' : '');
                    simplifiedContent.appendChild(headerClone);
                }});

                // 添加内容块指示器
                const paragraphs = content.querySelectorAll('p');
                const totalParagraphs = Math.min(paragraphs.length, 20);  // 限制段落数量
                for (let i = 0; i < totalParagraphs; i += 5) {{
                    const block = document.createElement('div');
                    block.style.height = '2px';
                    block.style.background = 'rgba(128, 128, 128, 0.3)';
                    block.style.margin = '1px 0';
                    simplifiedContent.appendChild(block);
                }}

                contentContainer.appendChild(simplifiedContent);
                minimapContent.appendChild(contentContainer);

                // 添加章节标记
                addMinimapChapterMarkers(simplifiedContent);
                
                // 更新视口位置
                updateMinimapViewport();
            }} catch (error) {{
                console.error('更新缩略图时出错:', error);
                minimapContent.innerHTML = '<div style="color: red; font-size: 10px; padding: 10px;">缩略图更新失败</div>';
            }} finally {{
                isUpdating = false;
            }}
        }}

        // 添加章节标记
        function addMinimapChapterMarkers(clonedContent) {{
            const headers = clonedContent.querySelectorAll('h1, h2, h3');
            const contentContainer = document.querySelector('.minimap-content-inner');
            
            headers.forEach(header => {{
                const marker = document.createElement('div');
                marker.className = 'minimap-chapter-marker';
                marker.style.position = 'absolute';
                marker.style.left = '0';
                marker.style.width = '100%';
                marker.style.height = '3px';
                marker.style.background = '#ff8c00';
                marker.style.top = (header.offsetTop * 0.15) + 8 + 'px';
                marker.style.pointerEvents = 'none';
                marker.style.zIndex = '1';
                if (contentContainer) {{
                    contentContainer.appendChild(marker);
                }}
            }});
        }}

        // 更新视口位置
        function updateMinimapViewport() {{
            if (!minimapViewport || !minimapContent || isDragging) return;

            try {{
                const scrollTop = window.scrollY;
                const documentHeight = document.documentElement.scrollHeight;
                const viewportHeight = window.innerHeight;
                
                // 避免除零错误
                if (documentHeight <= viewportHeight) {{
                    // 如果文档高度小于视口，显示整个文档
                    minimapViewport.style.top = '0px';
                    minimapViewport.style.height = '100%';
                    return;
                }}
                
                // 计算视口在文档中的位置比例
                const scrollProgress = scrollTop / (documentHeight - viewportHeight);
                const viewportHeightRatio = viewportHeight / documentHeight;
                
                // 获取缩略图内容的实际高度
                const contentElement = document.getElementById('content');
                const actualContentHeight = contentElement ? contentElement.offsetHeight : documentHeight;
                
                // 缩略图显示区域的高度（容器高度减去内边距）
                const minimapDisplayHeight = minimapContainer.offsetHeight - 16;
                
                // 计算内容在缩略图中的显示高度
                const scaledContentHeight = Math.min(actualContentHeight * minimapScale, minimapDisplayHeight);
                
                // 调整缩放比例，使视口更加明显
                const adjustedScale = 0.15; // 稍微增大缩放比例
                const adjustedHeight = actualContentHeight * adjustedScale;
                
                // 计算视口在缩略图中的位置（使用调整后的高度）
                const availableHeight = Math.min(adjustedHeight, minimapDisplayHeight);
                const viewportTop = scrollProgress * (availableHeight - viewportHeightRatio * availableHeight);
                const viewportHeightPx = Math.max(30, viewportHeightRatio * availableHeight); // 增加最小高度
                
                // 确保视口不超出缩略图范围
                const maxTop = availableHeight - viewportHeightPx;
                const finalTop = Math.max(0, Math.min(viewportTop, maxTop));
                
                // 批量更新样式，减少重排
                minimapViewport.style.top = finalTop + 'px';
                minimapViewport.style.height = viewportHeightPx + 'px';
                minimapViewport.style.background = 'rgba(100, 149, 237, 0.3)';
                minimapViewport.style.border = '3px solid rgba(100, 149, 237, 1)';
                minimapViewport.style.boxShadow = '0 0 8px rgba(100, 149, 237, 0.8)';
                minimapViewport.style.minHeight = '30px';
                minimapViewport.style.borderRadius = '2px';
                
                // 添加调试信息
                if (window.console && window.console.debug) {{
                    console.debug('视口更新:', {{
                        scrollProgress: (scrollProgress * 100).toFixed(1) + '%',
                        viewportHeightRatio: (viewportHeightRatio * 100).toFixed(1) + '%',
                        finalTop: finalTop.toFixed(1) + 'px',
                        viewportHeightPx: viewportHeightPx.toFixed(1) + 'px'
                    }});
                }}
            }} catch (error) {{
                console.error('更新视口位置时出错:', error);
            }}
        }}

        // 切换缩略图显示
        function toggleMinimap() {{
            isMinimapVisible = !isMinimapVisible;
            const toggle = document.getElementById('minimapToggle');
            const toolbarBtn = document.getElementById('minimapToolbarBtn');
            
            if (isMinimapVisible) {{
                minimapContainer.classList.remove('hidden');
                toggle.classList.add('active');
                if (toolbarBtn) {{
                    toolbarBtn.classList.add('active');
                    toolbarBtn.textContent = '隐藏缩略图';
                }}
                updateMinimap();
            }} else {{
                minimapContainer.classList.add('hidden');
                toggle.classList.remove('active');
                if (toolbarBtn) {{
                    toolbarBtn.classList.remove('active');
                    toolbarBtn.textContent = '缩略图';
                }}
            }}
            
            localStorage.setItem('minimapVisible', isMinimapVisible.toString());
        }}

        // 老板键模式
        let isBossMode = false;

        function initBossMode() {{
            // 获取原始标题
            const titleEl = document.getElementById('pageTitle');
            if (titleEl) {{
                originalTitle = titleEl.getAttribute('data-original-title') || document.title;
            }}
            
            // 监听页面可见性变化
            document.addEventListener('visibilitychange', function() {{
                handleVisibilityChange();
            }});

            // 监听窗口焦点变化（补充监听，确保在标签切换时也能触发）
            window.addEventListener('focus', function() {{
                handleVisibilityChange();
            }});
            
            window.addEventListener('blur', function() {{
                handleVisibilityChange();
            }});

            // 监听百度搜索框的回车键
            const searchInput = document.getElementById('baiduSearchInput');
            if (searchInput) {{
                searchInput.addEventListener('keypress', function(e) {{
                    if (e.key === 'Enter') {{
                        performBaiduSearch();
                    }}
                }});
            }}
        }}

        function handleVisibilityChange() {{
            // 检查页面是否隐藏
            if (document.hidden || !document.hasFocus()) {{
                // 页面不可见或失去焦点时，修改标题
                document.title = '百度一下,你就知道';
            }} else {{
                // 页面可见且有焦点时，恢复原始标题
                if (!isBossMode) {{
                    document.title = originalTitle;
                }}
            }}
        }}

        function toggleBossMode() {{
            isBossMode = !isBossMode;
            const bossModeDiv = document.getElementById('bossModeBaidu');
            const body = document.body;
            
            if (isBossMode) {{
                // 进入老板键模式
                bossModeDiv.style.display = 'block';
                document.title = '百度一下,你就知道';
                // 隐藏页面滚动
                body.style.overflow = 'hidden';
            }} else {{
                // 退出老板键模式
                bossModeDiv.style.display = 'none';
                document.title = originalTitle;
                body.style.overflow = '';
            }}
            // App Shell 中工具栏/书库按钮属于父页面，需通知它同步隐藏并伪装标签标题
            try {{
                if (window.parent !== window) {{
                    window.parent.postMessage({{ source: 'br-reader', type: 'boss-mode', active: isBossMode }}, '*');
                }}
            }} catch(e) {{}}
        }}
        // 供 App Shell 在外壳焦点下转发老板键（/）调用
        window.__brToggleBossMode = toggleBossMode;

        function performBaiduSearch() {{
            const searchInput = document.getElementById('baiduSearchInput');
            if (!searchInput) return;
            
            const keyword = searchInput.value.trim();
            if (keyword) {{
                // 在新标签页打开百度搜索
                const searchUrl = 'https://www.baidu.com/s?ie=utf-8&tn=baidu&wd=' + encodeURIComponent(keyword);
                window.open(searchUrl, '_blank');
            }}
        }}

        // 开始拖拽
        function startMinimapDrag(e) {{
            if (e.target === minimapViewport) return; // 不允许直接拖拽视口
            
            isDragging = true;
            dragStartY = e.clientY;
            dragStartScrollTop = window.scrollY;
            
            // 禁用过渡动画，提高响应性
            if (minimapViewport) {{
                minimapViewport.style.transition = 'none';
            }}
            
            e.preventDefault();
        }}

        // 处理拖拽
        function handleMinimapDrag(e) {{
            if (!isDragging) return;
            
            try {{
                const deltaY = e.clientY - dragStartY;
                const documentHeight = document.documentElement.scrollHeight;
                const viewportHeight = window.innerHeight;
                const scrollableHeight = documentHeight - viewportHeight;
                
                // 避免除零错误
                if (scrollableHeight <= 0) return;
                
                // 计算新的滚动位置
                const scrollRatio = deltaY / (minimapContainer.offsetHeight * minimapScale);
                const newScrollTop = dragStartScrollTop + (scrollRatio * scrollableHeight);
                
                // 限制滚动范围
                const clampedScrollTop = Math.max(0, Math.min(newScrollTop, scrollableHeight));
                
                // 使用 requestAnimationFrame 优化性能
                requestAnimationFrame(() => {{
                    window.scrollTo(0, clampedScrollTop);
                }});
            }} catch (error) {{
                console.error('拖拽处理时出错:', error);
            }}
        }}

        // 结束拖拽
        function endMinimapDrag() {{
            isDragging = false;
            
            // 恢复过渡动画
            if (minimapViewport) {{
                minimapViewport.style.transition = 'top 0.1s ease';
            }}
        }}

        // 加载设置
        function loadSettings() {{
            const saved = localStorage.getItem('readerSettings');
            if (saved) {{
                try {{
                    currentSettings = JSON.parse(saved);
                    applySettings(currentSettings);
                }} catch (e) {{
                    console.error('加载设置失败:', e);
                    // 使用默认设置
                    currentSettings = {str(BrowserReader.THEMES['light'])};
                    applySettings(currentSettings);
                }}
            }} else {{
                // 首次加载，检测系统主题
                const prefersDark = window.matchMedia('(prefers-color-scheme: dark)').matches;
                if (prefersDark) {{
                    currentSettings = themes['dark'];
                    applySettings(currentSettings);
                }} else {{
                    currentSettings = themes['light'];
                    applySettings(currentSettings);
                }}
            }}
            
            // 更新 toolbar-toggle-container 的位置
            setTimeout(updateToolbarTogglePosition, 100);
            
            // 恢复翻页模式状态
            const savedPaginationMode = localStorage.getItem('paginationMode');
            if (savedPaginationMode === 'true') {{
                console.log('恢复翻页模式状态');
                // 延迟切换到翻页模式，确保DOM完全加载
                setTimeout(() => {{
                    togglePaginationMode();
                }}, 500);
            }}
        }}
        
        
        
        // 获取主题名称
        function getThemeName(settings) {{
            for (const [name, theme] of Object.entries(themes)) {{
                if (theme.background === settings.background) {{
                    return name;
                }}
            }}
            return 'light';
        }}
        
        // 判断事件目标是否处于可编辑区域（输入框/文本域/下拉/富文本），此时不应触发快捷键
        function isEditableTarget(e) {{
            const t = e.target;
            if (!t) return false;
            const tag = t.tagName;
            if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true;
            if (t.isContentEditable) return true;
            return false;
        }}

        // 键盘快捷键
        document.addEventListener('keydown', function(e) {{
            // 防止输入框触发（笔记、翻译、生词等输入框聚焦时不响应任何快捷键）
            if (isEditableTarget(e)) return;

            // Ctrl/Cmd+F 打开阅读器搜索框（覆盖浏览器自带查找）
            if ((e.ctrlKey || e.metaKey) && (e.key === 'f' || e.key === 'F')) {{
                e.preventDefault();
                if (typeof toggleSearch === 'function') toggleSearch();
                return;
            }}

            switch(e.key) {{
                case 'ArrowUp':
                    if (isPaginationMode) {{
                        previousPage();
                    }} else {{
                        window.scrollBy({{ top: -window.innerHeight * 0.8, behavior: 'smooth' }});
                    }}
                    e.preventDefault();
                    break;
                case 'ArrowDown':
                    if (isPaginationMode) {{
                        nextPage();
                    }} else {{
                        window.scrollBy({{ top: window.innerHeight * 0.8, behavior: 'smooth' }});
                    }}
                    e.preventDefault();
                    break;
                case 'PageUp':
                    if (isPaginationMode) {{
                        previousPage();
                    }} else {{
                        window.scrollBy({{ top: -window.innerHeight * 0.9, behavior: 'smooth' }});
                    }}
                    e.preventDefault();
                    break;
                case 'PageDown':
                    if (isPaginationMode) {{
                        nextPage();
                    }} else {{
                        window.scrollBy({{ top: window.innerHeight * 0.9, behavior: 'smooth' }});
                    }}
                    e.preventDefault();
                    break;
                case 'Home':
                    scrollToTop();
                    e.preventDefault();
                    break;
                case 'End':
                    scrollToBottom();
                    e.preventDefault();
                    break;
                case '+':
                case '=':
                    changeFontSize(2);
                    e.preventDefault();
                    break;
                case '-':
                case '_':
                    changeFontSize(-2);
                    e.preventDefault();
                    break;
                case 'c':
                case 'C':
                    toggleTOC();
                    e.preventDefault();
                    break;
                case 's':
                    // 小写 s：打开搜索框（与工具栏"搜索"按钮一致）
                    if (typeof checkPermission === 'function' ? checkPermission('search.read') : true) {{
                        if (typeof toggleSearch === 'function') toggleSearch();
                    }}
                    e.preventDefault();
                    break;
                case 'S':
                    // 大写 S：同步进度（与点击工具栏"进度同步"按钮的即时同步动作一致）
                    if (typeof checkPermission === 'function' ? checkPermission('book.write') : true) {{
                        if (typeof manualSync === 'function') manualSync();
                    }}
                    e.preventDefault();
                    break;
                case 'b':
                case 'B':
                    toggleBookmark();
                    e.preventDefault();
                    break;
                case 'f':
                case 'F':
                    // 普通 f 不再触发全屏（避免误触）；Shift+F 仍为专注模式
                    if (e.shiftKey || e.key === 'F') {{
                        toggleFocusMode();
                    }}
                    e.preventDefault();
                    break;
                case 'a':
                case 'A':
                    toggleAutoScroll();
                    e.preventDefault();
                    break;
                case ' ':
                    // 空格键朗读选中的文本
                    const selection = window.getSelection().toString();
                    if (selection) {{
                        toggleSpeech();
                        e.preventDefault();
                    }}
                    break;
                case 'h':
                case 'H':
                    toggleKeyboardHint();
                    e.preventDefault();
                    break;
                case 'g':
                case 'G':
                    // 仅保留 Ctrl+G / Cmd+G 激活位置跳转；普通 g 不再绑定字体设置（已迁移到 t）
                    if (e.ctrlKey || e.metaKey) {{
                        togglePositionJump();
                        e.preventDefault();
                    }}
                    break;
                case 't':
                    // 小写 t：字体设置（原 g 快捷键迁移至此）
                    if (typeof checkPermission === 'function' ? checkPermission('settings.write') : true) {{
                        if (typeof toggleFontSettings === 'function') toggleFontSettings();
                    }}
                    e.preventDefault();
                    break;
                case 'T':
                    // 大写 T：打开/关闭顶部菜单栏（工具栏）
                    if (typeof toggleToolbar === 'function') toggleToolbar();
                    e.preventDefault();
                    break;
                case 'r':
                    // 小写 r：朗读切换（Ctrl/Cmd+R 不拦截，保留浏览器刷新）
                    if (e.ctrlKey || e.metaKey) break;
                    if (typeof toggleSpeech === 'function') toggleSpeech();
                    e.preventDefault();
                    break;
                case 'e':
                    // 小写 e：打开/复用编辑器浮层（与点击「编辑」按钮一致）
                    if (window.__brOpenEditor) window.__brOpenEditor();
                    e.preventDefault();
                    break;
                case 'n':
                case 'N':
                    toggleNotesMode();
                    e.preventDefault();
                    break;
                case 'p':
                case 'P':
                    togglePaginationMode();
                    e.preventDefault();
                    break;
                case 'm':
                case 'M':
                    toggleMinimap();
                    e.preventDefault();
                    break;
                case '/':
                    toggleBossMode();
                    e.preventDefault();
                    break;
                case ']':
                    if (checkPermission('settings.write')) changeParagraphSpacing(1);
                    e.preventDefault();
                    break;
                case '[':
                    if (checkPermission('settings.write')) changeParagraphSpacing(-1);
                    e.preventDefault();
                    break;
                case 'o':
                case 'O':
                    if (checkPermission('book.read')) showFileView();
                    e.preventDefault();
                    break;
                case 'w':
                case 'W':
                    toggleVocabPanel();
                    e.preventDefault();
                    break;
                case 'Escape':
                    if (document.fullscreenElement) {{
                        document.exitFullscreen();
                    }}
                    // 退出专注模式
                    if (isFocusMode) {{
                        toggleFocusMode();
                    }}
                    // 停止自动滚动
                    if (autoScrollInterval) {{
                        clearInterval(autoScrollInterval);
                        autoScrollInterval = null;
                        const btn = document.querySelector('button[onclick="toggleAutoScroll()"]');
                        if (btn) btn.classList.remove('active');
                        showNotification('自动滚动已停止');
                    }}
                    // 关闭搜索框
                    const searchContainer = document.getElementById('searchContainer');
                    if (searchContainer && searchContainer.classList.contains('show')) {{
                        toggleSearch();
                    }}
                    // 关闭目录
                    const toc = document.getElementById('tocContainer');
                    if (toc && toc.classList.contains('show')) {{
                        toggleTOC();
                    }}
                    // 关闭字体设置面板
                    const fontPanel = document.getElementById('fontSettingsPanel');
                    if (fontPanel && fontPanel.style.display !== 'none') {{
                        toggleFontSettings();
                    }}
                    // 关闭笔记面板
                    const notesPanel = document.getElementById('notesPanel');
                    if (notesPanel && notesPanel.style.display !== 'none') {{
                        closeNotesPanel();
                    }}
                    // 退出高亮模式
                    if (isHighlightMode) {{
                        toggleHighlightMode();
                    }}
                    // 关闭生词本面板
                    const vocabPanel = document.getElementById('vocabPanel');
                    if (vocabPanel && vocabPanel.classList.contains('show')) {{
                        vocabPanel.classList.remove('show');
                    }}
                    // 关闭查看文件弹窗
                    const fileViewModal = document.getElementById('fileViewModal');
                    if (fileViewModal && fileViewModal.style.display !== 'none') {{
                        fileViewModal.style.display = 'none';
                    }}
                    break;
            }}
        }});

        // 切换全屏
        function toggleFullscreen() {{
            if (!document.fullscreenElement) {{
                document.documentElement.requestFullscreen();
            }} else {{
                document.exitFullscreen();
            }}
        }}

        // 切换快捷键提示显示
        function toggleKeyboardHint() {{
            const hint = document.getElementById('keyboardHint');
            if (hint) {{
                hint.style.display = hint.style.display === 'none' ? 'block' : 'none';
            }}
        }}

        // 生成章节目录
        function generateTOC() {{
            const content = document.getElementById('content');
            const tocList = document.getElementById('tocList');

            if (!content || !tocList) return;

            tocList.innerHTML = '';

            // 获取所有标题
            const headers = content.querySelectorAll('h1, h2, h3');

            console.log('正在生成章节目录，找到的标题数量:', headers.length);
            headers.forEach((header, index) => {{
                const titleNumber = index + 1;
                const titleText = header.tagName + ' ' + header.textContent.substring(0, 50);
                console.log('标题', titleNumber + ':', titleText);
            }});

            if (headers.length === 0) {{
                tocList.innerHTML = '<li class="toc-item">' + (typeof t === 'function' ? t('browser_reader.no_chapters') : '暂无章节目录') + '</li>';
                console.log('未找到任何标题，请在文件内容中使用章节标题格式，如：');
                console.log('  - 第X章、第X节、第X回');
                console.log('  - Chapter X');
                console.log('  - Markdown格式：# 标题');
                console.log('  - 一、二、三、');
                return;
            }}

            // 为每个标题添加唯一ID
            headers.forEach((header, index) => {{
                if (!header.id) {{
                    const sectionId = 'section-' + index;
                    header.id = sectionId;
                }}
            }});

            // 生成目录项，添加章节序号
            let h1Count = 0;
            let h2Count = 0;

            headers.forEach((header, index) => {{
                const li = document.createElement('li');
                li.className = 'toc-item ' + header.tagName.toLowerCase();

                let chapterNumber = '';
                if (header.tagName.toLowerCase() === 'h1') {{
                    h1Count++;
                    h2Count = 0;
                    chapterNumber = h1Count + '. ';
                }} else if (header.tagName.toLowerCase() === 'h2') {{
                    h2Count++;
                    chapterNumber = h1Count + '.' + h2Count + ' ';
                }}

                // 截断过长的标题（超过30个字符）
                let titleText = header.textContent;
                if (titleText.length > 30) {{
                    titleText = titleText.substring(0, 30) + '...';
                }}

                li.textContent = chapterNumber + titleText;
                li.setAttribute('data-full-title', header.textContent); // 保存完整标题
                li.onclick = () => {{
                    // 滚动到对应位置
                    header.scrollIntoView({{ behavior: 'smooth', block: 'start' }});
                    // 高亮当前章节
                    document.querySelectorAll('.toc-item').forEach(item => item.classList.remove('active'));
                    li.classList.add('active');

                    // 关闭目录面板（可选）
                    // toggleTOC();
                }};
                tocList.appendChild(li);
            }});

            console.log('已生成章节目录，共', headers.length, '个章节');
            try {{ postTOCToShell(); }} catch(e) {{}}

            // 在目录面板添加搜索框
            addTOCSearch();
        }}

        // 为目录添加搜索功能
        function addTOCSearch() {{
            const tocContainer = document.getElementById('tocContainer');
            if (!tocContainer || tocContainer.querySelector('.toc-search')) return;

            // 在标题后面添加搜索框
            const tocHeader = tocContainer.querySelector('.toc-header');
            if (!tocHeader) return;

            const searchDiv = document.createElement('div');
            searchDiv.className = 'toc-search';
            searchDiv.style.cssText = 'padding: 8px 16px; border-bottom: 1px solid rgba(128, 128, 128, 0.3);';

            const searchInput = document.createElement('input');
            searchInput.type = 'text';
            searchInput.placeholder = '搜索章节...';
            searchInput.style.cssText = 'width: 100%; padding: 6px 10px; border: 1px solid rgba(128, 128, 128, 0.3); border-radius: 4px; background: rgba(128, 128, 128, 0.05); color: inherit; font-size: 14px; box-sizing: border-box;';

            searchInput.addEventListener('input', function(e) {{
                const searchText = e.target.value.toLowerCase();
                const tocItems = document.querySelectorAll('.toc-item');

                tocItems.forEach(item => {{
                    const fullTitle = item.getAttribute('data-full-title') || item.textContent;
                    if (fullTitle.toLowerCase().includes(searchText)) {{
                        item.style.display = 'block';
                    }} else {{
                        item.style.display = 'none';
                    }}
                }});
            }});

            searchDiv.appendChild(searchInput);
            tocContainer.insertBefore(searchDiv, tocContainer.querySelector('.toc-list'));
        }}

        // 切换目录显示
        function toggleTOC() {{
            const toc = document.getElementById('tocContainer');
            if (toc) {{
                toc.classList.toggle('show');
            }}
        }}

        // 监听滚动，高亮当前章节
        function highlightCurrentChapter() {{
            const headers = document.querySelectorAll('#content h1, #content h2, #content h3');
            const tocItems = document.querySelectorAll('.toc-item');

            if (headers.length === 0) return;

            let currentHeaderIndex = -1;
            const scrollPosition = window.scrollY + 100;

            for (let i = 0; i < headers.length; i++) {{
                const header = headers[i];
                if (header.offsetTop <= scrollPosition) {{
                    currentHeaderIndex = i;
                }} else {{
                    break;
                }}
            }}

            tocItems.forEach((item, index) => {{
                if (index === currentHeaderIndex) {{
                    item.classList.add('active');
                }} else {{
                    item.classList.remove('active');
                }}
            }});
        }}

        // 搜索功能
        let searchResults = [];
        let currentSearchIndex = 0;

        function toggleSearch() {{
            const searchContainer = document.getElementById('searchContainer');
            if (searchContainer) {{
                searchContainer.classList.toggle('show');
                if (searchContainer.classList.contains('show')) {{
                    document.getElementById('searchInput').focus();
                }}
            }}
        }}

        function handleSearchKeypress(event) {{
            if (event.key === 'Enter') {{
                searchText();
            }}
        }}

        function searchText() {{
            const searchQuery = document.getElementById('searchInput').value.trim();
            if (!searchQuery) return;

            const content = document.getElementById('content');
            if (!content) return;

            // 清除之前的搜索结果高亮
            clearSearchHighlights();

            // 查找所有文本节点
            const walker = document.createTreeWalker(
                content,
                NodeFilter.SHOW_TEXT,
                null,
                false
            );

            const nodes = [];
            let node;
            while ((node = walker.nextNode())) {{
                if (node.textContent.toLowerCase().includes(searchQuery.toLowerCase())) {{
                    nodes.push(node);
                }}
            }}

            // 高亮搜索结果
            searchResults = [];
            const regex = new RegExp('(' + searchQuery + ')', 'gi');

            nodes.forEach((node, index) => {{
                const span = document.createElement('span');
                span.innerHTML = node.textContent.replace(regex, '<mark style="background: yellow; padding: 0 2px;">$1</mark>');
                node.parentNode.replaceChild(span, node);
                searchResults.push(span);
            }});

            document.getElementById('searchCount').textContent = '找到 ' + searchResults.length + ' 个结果';
            currentSearchIndex = 0;

            if (searchResults.length > 0) {{
                highlightSearchResult(0);
            }}
        }}

        function searchNext() {{
            if (searchResults.length === 0) return;

            // 清除当前高亮
            if (searchResults[currentSearchIndex]) {{
                searchResults[currentSearchIndex].querySelectorAll('mark').forEach(mark => {{
                    mark.style.background = 'yellow';
                }});
            }}

            // 移动到下一个结果
            currentSearchIndex = (currentSearchIndex + 1) % searchResults.length;
            highlightSearchResult(currentSearchIndex);
        }}

        function highlightSearchResult(index) {{
            const result = searchResults[index];
            if (!result) return;

            const marks = result.querySelectorAll('mark');
            marks.forEach(mark => {{
                mark.style.background = 'orange';
            }});

            // 滚动到搜索结果
            result.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
        }}

        function clearSearchHighlights() {{
            const content = document.getElementById('content');
            if (!content) return;

            const marks = content.querySelectorAll('mark');
            if (!marks.length) return;
            marks.forEach(mark => {{
                const parent = mark.parentNode;
                parent.replaceChild(document.createTextNode(mark.textContent), mark);
            }});
            content.normalize();
        }}

        // 书签功能
        function toggleBookmark() {{
            const bookmarkBtn = document.getElementById('bookmarkBtn');
            const scrollTop = window.scrollY;
            const progress = (scrollTop / (document.documentElement.scrollHeight - window.innerHeight)) * 100;

            if (bookmarkBtn.classList.contains('bookmarked')) {{
                // 移除书签
                bookmarkBtn.classList.remove('bookmarked');
                localStorage.removeItem('bookmark');
                console.log('书签已移除');
            }} else {{
                // 添加书签
                bookmarkBtn.classList.add('bookmarked');
                localStorage.setItem('bookmark', JSON.stringify({{
                    scrollTop: scrollTop,
                    progress: progress,
                    timestamp: Date.now()
                }}));
                console.log('书签已添加:', scrollTop, progress.toFixed(2) + '%');
            }}
        }}

        function loadBookmark() {{
            const bookmarkData = localStorage.getItem('bookmark');
            if (bookmarkData) {{
                try {{
                    const bookmark = JSON.parse(bookmarkData);
                    const bookmarkBtn = document.getElementById('bookmarkBtn');
                    if (bookmarkBtn) {{
                        bookmarkBtn.classList.add('bookmarked');
                    }}
                    console.log('已加载书签:', bookmark);
                }} catch (e) {{
                    console.error('加载书签失败:', e);
                }}
            }}
        }}

        function jumpToBookmark() {{
            const bookmarkData = localStorage.getItem('bookmark');
            if (bookmarkData) {{
                try {{
                    const bookmark = JSON.parse(bookmarkData);
                    window.scrollTo({{ top: bookmark.scrollTop, behavior: 'smooth' }});
                    console.log('已跳转到书签位置');
                }} catch (e) {{
                    console.error('跳转到书签失败:', e);
                }}
            }}
        }}

        // 阅读统计
        let readingTimer = null;

        function updateReadingStats() {{
            const elapsedTime = Math.floor((Date.now() - readingStartTime) / 1000);

            document.getElementById('readingTime').textContent = formatReadingDuration(elapsedTime);

            // 大面板展开时同步刷新时间，其余统计仍由低频定时器更新
            if (statsPanelVisible) {{
                const sessionElapsed = Math.floor((Date.now() - sessionStartTime) / 1000);
                document.getElementById('totalReadingTime').textContent =
                    formatReadingDuration(totalReadingTime + sessionElapsed);
                document.getElementById('sessionReadingTime').textContent =
                    formatReadingDuration(sessionElapsed);
            }}

            // 计算已读字数（基于滚动位置）
            const scrollTop = window.scrollY;
            const scrollHeight = document.documentElement.scrollHeight;
            const clientHeight = window.innerHeight;
            const scrollableHeight = Math.max(scrollHeight - clientHeight, 1);
            const progress = Math.min(1, Math.max(0, scrollTop / scrollableHeight));

            // 估算总字数：复用进度保存路径已建立的缓存，避免每秒扫描整篇正文
            const content = document.getElementById('content');
            if (content) {{
                let totalWords = window.cachedWordCount;
                if (!totalWords) {{
                    totalWords = content.textContent.replace(/\\s+/g, '').length;
                    window.cachedWordCount = totalWords;
                }}
                const readWords = Math.floor(totalWords * progress);
                document.getElementById('wordCount').textContent = readWords;

                // 用累计时长计算平均阅读速度，避免刚过整分钟时才显示速度
                const elapsedMinutes = elapsedTime / 60;
                const speed = elapsedMinutes > 0 ? Math.round(readWords / elapsedMinutes) : 0;
                document.getElementById('readingSpeed').textContent = speed.toLocaleString() + ' 字/分';
            }}
        }}
        
// 尝试分割元素
        function trySplitElement(element, remainingHeight, lineHeight) {{
            // 只对段落和文本元素进行分割
            const tagName = element.tagName.toLowerCase();
            if (tagName === 'p' || tagName === 'div' || tagName === 'span') {{
                const text = element.textContent.trim();
                if (text.length > 0) {{
                    return true; // 文本元素可以分割
                }}
            }}
            return false; // 其他元素不分割
        }}
        
        // 分割元素内容
        function splitElementContent(element, remainingHeight, lineHeight) {{
            const clone = element.cloneNode(true);
            document.body.appendChild(clone);
            clone.style.position = 'absolute';
            clone.style.visibility = 'hidden';
            clone.style.height = 'auto';
            
            const originalHeight = clone.offsetHeight;
            document.body.removeChild(clone);
            
            // 如果元素高度小于剩余高度，不需要分割
            if (originalHeight <= remainingHeight) {{
                return {{
                    firstPart: element,
                    secondPart: null
                }};
            }}
            
            // 计算可以显示的行数
            const availableLines = Math.floor(remainingHeight / lineHeight);
            if (availableLines <= 0) {{
                return {{
                    firstPart: null,
                    secondPart: element
                }};
            }}
            
            // 分割文本内容
            const text = element.textContent.trim();
            const words = text.split('');
            const wordsPerLine = Math.ceil(text.length / (originalHeight / lineHeight));
            const wordsToFit = availableLines * wordsPerLine;
            
            if (wordsToFit >= words.length) {{
                return {{
                    firstPart: element,
                    secondPart: null
                }};
            }}
            
            // 创建两个新元素
            const firstPart = element.cloneNode(false);
            const secondPart = element.cloneNode(false);
            
            // 分割文本
            const firstText = words.slice(0, wordsToFit).join('');
            const secondText = words.slice(wordsToFit).join('');
            
            firstPart.textContent = firstText;
            secondPart.textContent = secondText;
            
            return {{
                firstPart: firstPart,
                secondPart: secondPart
            }};
        }}
        
        // 智能内容分页函数 - 确保内容完整显示
        function paginateContent() {{
            const content = document.getElementById('content');
            const pageContainer = document.getElementById('paginationContainer');
            const pageContent = document.getElementById('pageContent');

            if (!content || !pageContainer || !pageContent) {{
                console.error('分页失败：缺少必要的DOM元素');
                return;
            }}

            // 确保容器有正确的尺寸
            if (pageContainer.offsetHeight === 0 || pageContainer.offsetWidth === 0) {{
                console.error('分页失败：容器尺寸为0');
                return;
            }}

            const containerHeight = pageContainer.offsetHeight;
            const containerWidth = pageContainer.offsetWidth;
            const pageContentStyle = window.getComputedStyle(pageContent);
            const paddingTop = parseInt(pageContentStyle.paddingTop) || 40;
            const paddingBottom = parseInt(pageContentStyle.paddingBottom) || 40;
            const paddingLeft = parseInt(pageContentStyle.paddingLeft) || 40;
            const paddingRight = parseInt(pageContentStyle.paddingRight) || 40;
            // 预留一定安全余量，吸收块级元素之间的 margin，避免内容被裁切
            const availableHeight = containerHeight - paddingTop - paddingBottom - 40;

            if (containerWidth <= 0 || availableHeight <= 0) {{
                console.error('容器尺寸无效，无法进行分页');
                return;
            }}

            // 测试容器：与 pageContent 同宽、同内边距、同字体，用于精确测量元素高度
            const testContainer = document.createElement('div');
            const testWidth = containerWidth - paddingLeft - paddingRight;
            testContainer.style.position = 'absolute';
            testContainer.style.top = '-9999px';
            testContainer.style.left = '-9999px';
            testContainer.style.width = testWidth + 'px';
            testContainer.style.padding = paddingTop + 'px ' + paddingRight + 'px ' + paddingBottom + 'px ' + paddingLeft + 'px';
            testContainer.style.fontFamily = pageContentStyle.fontFamily;
            testContainer.style.fontSize = pageContentStyle.fontSize;
            testContainer.style.lineHeight = pageContentStyle.lineHeight;
            testContainer.style.visibility = 'hidden';
            document.body.appendChild(testContainer);

            function marginOf(el) {{
                const cs = window.getComputedStyle(el);
                return (parseFloat(cs.marginTop) || 0) + (parseFloat(cs.marginBottom) || 0);
            }}
            function measure(el) {{
                testContainer.innerHTML = '';
                testContainer.appendChild(el);
                return testContainer.offsetHeight + marginOf(el);
            }}

            // 将一段文本拆分为多个“刚好能放进一页”的片段（CJK 按字、英文按词切分）
            function splitText(text, avail) {{
                if (!text) return [];
                const tokens = text.match(/[\\u4e00-\\u9fff\\u3400-\\u4dbf\\u3000-\\u303f\\uff00-\\uffef]|[^\\s\\u4e00-\\u9fff\\u3400-\\u4dbf\\u3000-\\u303f\\uff00-\\uffef]+|\\s+/g) || [text];
                const frags = [];
                let start = 0;
                while (start < tokens.length) {{
                    let lo = start, hi = tokens.length - 1, best = start;
                    while (lo <= hi) {{
                        const mid = (lo + hi) >> 1;
                        const f = document.createElement('span');
                        f.textContent = tokens.slice(start, mid + 1).join('');
                        if (measure(f) <= avail) {{ best = mid; lo = mid + 1; }} else {{ hi = mid - 1; }}
                    }}
                    const f = document.createElement('span');
                    f.textContent = tokens.slice(start, best + 1).join('');
                    frags.push(f);
                    start = best + 1;
                }}
                return frags;
            }}

            // 递归地把一个元素拆成多个“均不超出一页高度”的片段元素（保留标签结构）
            function fragmentize(el, avail) {{
                const kids = Array.from(el.childNodes);
                const hasElem = kids.some(function (n) {{ return n.nodeType === 1; }});
                if (!hasElem) {{
                    return splitText(el.textContent || '', avail).map(function (p) {{
                        const c = el.cloneNode(false);
                        c.appendChild(p);
                        return c;
                    }});
                }}
                const subFrags = [];
                kids.forEach(function (ch) {{
                    if (ch.nodeType === 3) {{
                        splitText(ch.textContent || '', avail).forEach(function (p) {{
                            const tmp = document.createElement('span');
                            tmp.appendChild(p);
                            subFrags.push(tmp);
                        }});
                    }} else if (ch.nodeType === 1) {{
                        fragmentize(ch, avail).forEach(function (f) {{ subFrags.push(f); }});
                    }}
                }});
                // 把子片段打包进若干“el 的克隆”片段中，避免单个片段超出一页
                const wrappers = [];
                let cur = el.cloneNode(false);
                let curH = marginOf(el);
                subFrags.forEach(function (sf) {{
                    const added = measure(sf);
                    if (curH + added > avail && cur.childNodes.length > 0) {{
                        wrappers.push(cur);
                        cur = el.cloneNode(false);
                        curH = marginOf(el);
                    }}
                    cur.appendChild(sf.cloneNode(true));
                    curH += added;
                }});
                if (cur.childNodes.length > 0) wrappers.push(cur);
                return wrappers;
            }}

            const elements = Array.from(content.children);
            pages = [];
            let currentPage = document.createElement('div');
            currentPage.className = 'page';
            let currentHeight = 0;

            elements.forEach(function (element) {{
                const frags = fragmentize(element.cloneNode(true), availableHeight);
                frags.forEach(function (frag) {{
                    const h = measure(frag);
                    if (currentHeight + h > availableHeight && currentPage.children.length > 0) {{
                        pages.push(currentPage);
                        currentPage = document.createElement('div');
                        currentPage.className = 'page';
                        currentHeight = 0;
                    }}
                    currentPage.appendChild(frag);
                    currentHeight += h;
                }});
            }});

            if (currentPage.children.length > 0) pages.push(currentPage);

            document.body.removeChild(testContainer);
            document.getElementById('totalPages').textContent = pages.length;
            console.log('分页完成，共 ' + pages.length + ' 页');
        }}
        
        // 显示指定页面 - 确保内容完整显示
        function showPage(pageIndex, direction = 'next') {{
            if (pageIndex < 0 || pageIndex >= pages.length) return;
            
            const pageContent = document.getElementById('pageContent');
            if (!pageContent) return;
            
            currentPageIndex = pageIndex;
            
            // 更新页码显示和按钮状态
            document.getElementById('currentPage').textContent = pageIndex + 1;
            document.getElementById('pageJumpInput').value = pageIndex + 1;
            document.getElementById('pageJumpInput').max = pages.length;
            document.getElementById('prevPageBtn').disabled = pageIndex === 0;
            document.getElementById('nextPageBtn').disabled = pageIndex === pages.length - 1;
            
            // 计算并更新阅读进度
            updatePaginationProgress();
            
            // 确保页面内容完整
            const pageData = pages[pageIndex];
            if (!pageData) {{
                console.error('页面数据不存在:', pageIndex);
                return;
            }}
            
            console.log('显示页面 ' + (pageIndex + 1) + '/' + pages.length + '，包含 ' + pageData.children.length + ' 个元素');
            
            // 根据不同的翻页效果应用不同的动画
            if (pageEffect === 'none') {{
                // 无效果，直接更新内容
                pageContent.innerHTML = '';
                pageContent.appendChild(pageData.cloneNode(true));
            }} else if (pageEffect === 'realistic') {{
                // 仿真翻页效果
                applyRealisticFlipWithContent(pageContent, pageIndex, direction);
            }} else if (pageEffect === 'book') {{
                // 书页翻页效果
                applyBookFlipWithContent(pageContent, pageIndex, direction);
            }} else {{
                // 其他效果
                applyOtherEffectWithContent(pageContent, pageIndex, direction);
            }}
            
            // 延迟更新样式，确保内容已经加载
            setTimeout(() => {{
                updatePaginationStyles(currentSettings);
                // 验证内容是否完整显示
                const displayedContent = pageContent.querySelector('.page, .book-page');
                if (displayedContent) {{
                    console.log('页面内容验证: ' + displayedContent.children.length + ' 个元素已显示');
                }}
            }}, 100);
        }}
        
        // 应用仿真翻页效果并更新内容
        function applyRealisticFlipWithContent(element, pageIndex, direction) {{
            // 创建新内容容器
            const newContent = document.createElement('div');
            newContent.className = 'page-content realistic-flip';
            newContent.innerHTML = '';
            newContent.appendChild(pages[pageIndex].cloneNode(true));
            
            // 添加阴影效果
            const shadowLeft = document.createElement('div');
            shadowLeft.className = 'page-shadow page-shadow-left';
            
            const shadowRight = document.createElement('div');
            shadowRight.className = 'page-shadow page-shadow-right';
            
            newContent.appendChild(shadowLeft);
            newContent.appendChild(shadowRight);
            
            // 根据方向应用不同的翻页效果
            if (direction === 'next') {{
                newContent.classList.add('realistic-flip-left');
                shadowLeft.classList.add('active');
            }} else {{
                newContent.classList.add('realistic-flip-right');
                shadowRight.classList.add('active');
            }}
            
            // 替换内容
            element.parentNode.replaceChild(newContent, element);
            newContent.id = 'pageContent';
            
            // 动画结束后移除效果类
            setTimeout(() => {{
                newContent.className = 'page-content';
                // 移除阴影元素
                const shadows = newContent.querySelectorAll('.page-shadow');
                shadows.forEach(shadow => shadow.remove());
            }}, 800);
        }}
        
        // 应用书页翻页效果并更新内容
        function applyBookFlipWithContent(element, pageIndex, direction) {{
            // 使用DocumentFragment优化性能
            const fragment = document.createDocumentFragment();
            
            // 创建新内容容器
            const newContent = document.createElement('div');
            newContent.className = 'page-content book-flip';
            newContent.innerHTML = '';
            newContent.appendChild(pages[pageIndex].cloneNode(true));
            
            // 创建效果元素
            const effects = [];
            
            // 添加书页阴影效果
            const bookShadowNext = document.createElement('div');
            bookShadowNext.className = 'page-book-shadow page-book-shadow-next';
            effects.push(bookShadowNext);
            
            const bookShadowPrev = document.createElement('div');
            bookShadowPrev.className = 'page-book-shadow page-book-shadow-prev';
            effects.push(bookShadowPrev);
            
            // 添加页面弯曲效果
            const pageCurve = document.createElement('div');
            pageCurve.className = 'page-curve';
            effects.push(pageCurve);
            
            // 添加页面厚度效果
            const thicknessRight = document.createElement('div');
            thicknessRight.className = 'page-thickness page-thickness-right';
            effects.push(thicknessRight);
            
            const thicknessLeft = document.createElement('div');
            thicknessLeft.className = 'page-thickness page-thickness-left';
            effects.push(thicknessLeft);
            
            // 批量添加效果元素
            effects.forEach(effect => newContent.appendChild(effect));
            
            // 根据方向应用不同的翻页效果
            if (direction === 'next') {{
                requestAnimationFrame(() => {{
                    newContent.classList.add('book-flip-next');
                    bookShadowNext.classList.add('active');
                    pageCurve.classList.add('active');
                    thicknessRight.classList.add('active');
                    pageGloss.classList.add('active');
                    
                    // 添加动态阴影效果
                    setTimeout(() => {{
                        bookShadowNext.style.opacity = '0.8';
                    }}, 200);
                }});
            }} else {{
                requestAnimationFrame(() => {{
                    newContent.classList.add('book-flip-prev');
                    bookShadowPrev.classList.add('active');
                    pageCurve.classList.add('active');
                    thicknessLeft.classList.add('active');
                    pageGloss.classList.add('active');
                    
                    // 添加动态阴影效果
                    setTimeout(() => {{
                        bookShadowPrev.style.opacity = '0.8';
                    }}, 200);
                }});
            }}
            
            // 替换内容
            element.parentNode.replaceChild(newContent, element);
            newContent.id = 'pageContent';
            
            // 使用更精确的动画结束检测
            const handleAnimationEnd = () => {{
                newContent.className = 'page-content';
                // 移除所有效果元素
                const effectsToRemove = newContent.querySelectorAll('.page-book-shadow, .page-curve, .page-thickness');
                effectsToRemove.forEach(effect => effect.remove());
            }};
            
            // 使用setTimeout确保动画完成
            setTimeout(handleAnimationEnd, 800);
        }}
        
        // 应用其他翻页效果并更新内容
        function applyOtherEffectWithContent(element, pageIndex, direction) {{
            // 创建新内容容器
            const newContent = document.createElement('div');
            newContent.className = 'page-content';
            newContent.innerHTML = '';
            newContent.appendChild(pages[pageIndex].cloneNode(true));
            
            // 应用效果
            switch(pageEffect) {{
                case 'slide':
                    newContent.classList.add('slide-effect');
                    break;
                case 'fade':
                    newContent.classList.add('fade-effect');
                    break;
                case 'flip':
                    newContent.classList.add('flip-effect');
                    break;
            }}
            
            // 替换内容
            element.parentNode.replaceChild(newContent, element);
            newContent.id = 'pageContent';
            
            // 动画结束后移除效果类
            setTimeout(() => {{
                newContent.className = 'page-content';
            }}, 300);
        }}
        
        
        
        // 应用翻页效果
        function applyPageEffect(element, effect, direction = 'next') {{
            element.className = 'page-content';
            
            switch(effect) {{
                case 'slide':
                    element.classList.add('slide-effect');
                    break;
                case 'fade':
                    element.classList.add('fade-effect');
                    break;
                case 'flip':
                    element.classList.add('flip-effect');
                    break;
                case 'realistic':
                    applyRealisticFlipEffect(element, direction);
                    break;
                case 'book':
                    applyBookFlipEffect(element, direction);
                    break;
            }}
        }}
        
        // 应用简洁的3D书页翻页效果 (参考test.html)
        function applyBookFlipEffect(element, direction) {{
            // 创建书页容器
            const bookContainer = document.createElement('div');
            bookContainer.className = 'book-container';
            
            // 创建页面内容
            const pageContent = element.innerHTML;
            const pageStyles = window.getComputedStyle(element);
            
            // 创建正面页面
            const frontPage = document.createElement('div');
            frontPage.className = 'book-page front';
            frontPage.innerHTML = pageContent;
            frontPage.style.cssText = 
                'font-family: ' + pageStyles.fontFamily + ';' +
                'font-size: ' + pageStyles.fontSize + ';' +
                'line-height: ' + pageStyles.lineHeight + ';' +
                'color: ' + pageStyles.color + ';' +
                'background: ' + pageStyles.backgroundColor + ';';
            
            // 创建背面页面
            const backPage = document.createElement('div');
            backPage.className = 'book-page back';
            backPage.innerHTML = pageContent;
            backPage.style.cssText = frontPage.style.cssText;
            
            // 创建书页
            const sheet = document.createElement('div');
            sheet.className = 'page-content book-flip';
            if (direction === 'next') {{
                sheet.classList.add('book-flip-next');
            }} else {{
                sheet.classList.add('book-flip-prev');
            }}
            
            sheet.appendChild(frontPage);
            sheet.appendChild(backPage);
            bookContainer.appendChild(sheet);
            
            // 替换原元素
            element.parentNode.replaceChild(bookContainer, element);
            bookContainer.id = 'pageContent';
            
            // 动画结束后清理
            setTimeout(() => {{
                if (direction === 'next') {{
                    sheet.classList.remove('book-flip-next');
                }} else {{
                    sheet.classList.remove('book-flip-prev');
                }}
            }}, 1000);
        }}
        
        // 应用仿真翻页效果
        function applyRealisticFlipEffect(element, direction) {{
            element.classList.add('realistic-flip');
            
            // 添加阴影效果
            const shadowLeft = document.createElement('div');
            shadowLeft.className = 'page-shadow page-shadow-left';
            
            const shadowRight = document.createElement('div');
            shadowRight.className = 'page-shadow page-shadow-right';
            
            element.appendChild(shadowLeft);
            element.appendChild(shadowRight);
            
            // 根据方向应用不同的翻页效果
            if (direction === 'next') {{
                element.classList.add('realistic-flip-left');
                shadowLeft.classList.add('active');
            }} else {{
                element.classList.add('realistic-flip-right');
                shadowRight.classList.add('active');
            }}
            
            // 动画结束后移除阴影
            setTimeout(() => {{
                if (shadowLeft.parentNode) shadowLeft.remove();
                if (shadowRight.parentNode) shadowRight.remove();
            }}, 600);
        }}
        
        // 上一页
        function previousPage() {{
            if (currentPageIndex > 0) {{
                showPage(currentPageIndex - 1, 'prev');
            }}
        }}
        
        // 下一页
        function nextPage() {{
            if (currentPageIndex < pages.length - 1) {{
                showPage(currentPageIndex + 1, 'next');
            }}
        }}
        
        // 跳转到指定页
        function jumpToPage() {{
            const input = document.getElementById('pageJumpInput');
            const targetPage = parseInt(input.value) - 1;
            
            if (targetPage >= 0 && targetPage < pages.length) {{
                // 确定翻页方向
                const direction = targetPage > currentPageIndex ? 'next' : 'prev';
                showPage(targetPage, direction);
            }} else {{
                input.value = currentPageIndex + 1;
                showNotification('页码超出范围');
            }}
        }}
        
        // 执行分页和导航的辅助函数
        function performPaginationAndNavigation() {{
            // 获取当前滚动位置（在分页前获取）
            const scrollTop = window.scrollY;
            const documentHeight = document.documentElement.scrollHeight;
            const clientHeight = window.innerHeight;
            const scrollProgress = scrollTop / (documentHeight - clientHeight);
            
            // 分页
            paginateContent();
            
            // 根据当前滚动位置计算应该显示的页码
            if (scrollProgress > 0 && pages.length > 0) {{
                const targetPage = Math.min(Math.floor(scrollProgress * pages.length), pages.length - 1);
                console.log('根据滚动位置计算目标页码:', targetPage + 1, '/', pages.length, '进度:', (scrollProgress * 100).toFixed(1) + '%');
                showPage(targetPage);
            }} else {{
                showPage(0);
            }}
            
            // 更新翻页模式的样式
            updatePaginationStyles(currentSettings);
        }}
        
        // 切换翻页模式
        function togglePaginationMode() {{
            const toggle = document.getElementById('paginationModeToggle');
            const icon = document.getElementById('paginationModeIcon');
            const text = document.getElementById('paginationModeText');
            const content = document.getElementById('content');
            const paginationContainer = document.getElementById('paginationContainer');
            const paginationControls = document.getElementById('paginationControls');
            const toolbar = document.querySelector('.toolbar');
            
            isPaginationMode = !isPaginationMode;
            
            // 保存翻页模式状态到localStorage
            localStorage.setItem('paginationMode', isPaginationMode.toString());
            console.log('保存翻页模式状态:', isPaginationMode);
            
            if (isPaginationMode) {{
                // 进入翻页模式
                toggle.classList.add('active');
                icon.textContent = '📄';
                text.textContent = '滚动模式';
                
                // 隐藏原始内容，显示翻页容器
                content.style.display = 'none';
                paginationContainer.style.display = 'block';
                paginationControls.style.display = 'flex';
                
                // 显示进度条和进度信息
                const progressBar = document.querySelector('.progress-bar');
                const progressInfo = document.getElementById('progressInfo');
                if (progressBar) progressBar.style.display = 'block';
                if (progressInfo) progressInfo.style.display = 'block';
                
                // 延迟分页，确保翻页容器完全渲染
                setTimeout(() => {{
                    // 检查容器是否有有效尺寸
                    const containerHeight = paginationContainer.offsetHeight;
                    const containerWidth = paginationContainer.offsetWidth;
                    
                    console.log('翻页容器初始尺寸:', containerWidth, 'x', containerHeight);
                    
                    // 如果容器尺寸太小，说明还没有完全渲染，需要等待更长时间
                    if (containerHeight < 200) {{
                        console.log('容器高度不足，等待更长时间...');
                        setTimeout(() => {{
                            const newHeight = paginationContainer.offsetHeight;
                            const newWidth = paginationContainer.offsetWidth;
                            console.log('翻页容器最终尺寸:', newWidth, 'x', newHeight);
                            
                            performPaginationAndNavigation();
                        }}, 500);
                    }} else {{
                        performPaginationAndNavigation();
                    }}
                }}, 300); // 延迟300ms确保容器完全渲染
                
                // 隐藏滚动相关功能
                if (toolbar) {{
                    const scrollBtn = toolbar.querySelector('button[onclick*="AutoScroll"]');
                    if (scrollBtn) scrollBtn.style.display = 'none';
                }}
                
                showNotification('已进入翻页模式');
            }} else {{
                // 退出翻页模式
                toggle.classList.remove('active');
                icon.textContent = '📖';
                text.textContent = '翻页模式';
                
                // 显示原始内容，隐藏翻页容器
                content.style.display = 'block';
                paginationContainer.style.display = 'none';
                paginationControls.style.display = 'none';
                
                // 隐藏进度条和进度信息（如果是在专注模式下）
                if (isFocusMode) {{
                    const progressBar = document.querySelector('.progress-bar');
                    const progressInfo = document.getElementById('progressInfo');
                    if (progressBar) progressBar.style.display = 'none';
                    if (progressInfo) progressInfo.style.display = 'none';
                }}
                
                // 显示滚动相关功能
                if (toolbar) {{
                    const scrollBtn = toolbar.querySelector('button[onclick*="AutoScroll"]');
                    if (scrollBtn) scrollBtn.style.display = '';
                }}
                
                // 根据当前页码计算滚动位置
                if (pages.length > 0 && currentPageIndex > 0) {{
                    const pageProgress = currentPageIndex / pages.length;
                    const documentHeight = document.documentElement.scrollHeight;
                    const clientHeight = window.innerHeight;
                    const scrollableHeight = documentHeight - clientHeight;
                    const targetScrollTop = Math.round(pageProgress * scrollableHeight);
                    
                    console.log('根据页码计算滚动位置:', targetScrollTop + 'px', '页码:', currentPageIndex + 1, '/', pages.length, '进度:', (pageProgress * 100).toFixed(1) + '%');
                    
                    // 延迟滚动，确保DOM完全渲染
                    setTimeout(() => {{
                        window.scrollTo({{ top: targetScrollTop, behavior: 'smooth' }});
                    }}, 100);
                }}
                
                // 停止自动翻页
                if (autoPageTurnTimer) {{
                    clearInterval(autoPageTurnTimer);
                    autoPageTurnTimer = null;
                }}
                
                showNotification('已退出翻页模式');
            }}
        }}
        
        // 切换翻页设置面板
        function togglePaginationSettings() {{
            const panel = document.getElementById('paginationSettings');
            panel.classList.toggle('show');
        }}
        
        // 改变翻页效果
        function changePageEffect(effect) {{
            pageEffect = effect;
            localStorage.setItem('pageEffect', effect);
            showNotification('翻页效果已更改');
        }}
        
        // 改变自动翻页
        function changeAutoPageTurn(interval) {{
            autoPageTurnInterval = parseInt(interval);
            
            // 清除现有定时器
            if (autoPageTurnTimer) {{
                clearInterval(autoPageTurnTimer);
                autoPageTurnTimer = null;
            }}
            
            // 设置新的定时器
            if (autoPageTurnInterval > 0 && isPaginationMode) {{
                autoPageTurnTimer = setInterval(() => {{
                    if (currentPageIndex < pages.length - 1) {{
                        nextPage();
                    }} else {{
                        // 到达最后一页，停止自动翻页
                        clearInterval(autoPageTurnTimer);
                        autoPageTurnTimer = null;
                        showNotification('已到达最后一页，自动翻页已停止');
                    }}
                }}, autoPageTurnInterval * 1000);
                
                showNotification('自动翻页已开启，每' + autoPageTurnInterval + '秒翻页');
            }} else {{
                showNotification('自动翻页已关闭');
            }}
            
            localStorage.setItem('autoPageTurnInterval', interval);
        }}
        
        // 重置翻页设置
        function resetPaginationSettings() {{
            document.getElementById('pageEffectSelect').value = 'none';
            document.getElementById('autoPageTurnSelect').value = 'off';
            
            changePageEffect('none');
            changeAutoPageTurn(0);
            
            showNotification('翻页设置已重置');
        }}
        
        // 监听滚动事件，更新进度和当前章节
        window.addEventListener('scroll', () => {{
            if (!isPaginationMode) {{
                updateProgress();
                highlightCurrentChapter();
            }}
        }});
        
        // 监听窗口大小改变，重新计算分页
        window.addEventListener('resize', () => {{
            if (isPaginationMode) {{
                paginateContent();
            }}
            // 更新 toolbar-toggle-container 的位置
            updateToolbarTogglePosition();
        }});
        
        // 页面加载时恢复设置和进度
        window.onload = function() {{
            loadSettings();

            // 兜底重绘：所有资源（含正文）加载完成后，再次套上笔记/高亮图标。
            // 刷新页面时若 DOMContentLoaded 阶段正文尚未就绪或重绘被其他因素跳过，这里补齐。
            // 同时按当前 BOOK_ID 重新加载标注数组，避免初始化阶段加载到的不是本书数据。
            if (typeof notes !== 'undefined') notes = loadBookArr('reader_notes');
            if (typeof highlights !== 'undefined') highlights = loadBookArr('reader_highlights');
            console.log('[笔记重绘] 当前 BOOK_ID=', (typeof BOOK_ID !== 'undefined' ? BOOK_ID : '?'),
                        ' 笔记数=', (typeof notes !== 'undefined' ? notes.length : '?'),
                        ' 高亮数=', (typeof highlights !== 'undefined' ? highlights.length : '?'));
            if (typeof reapplyAllNoteAnchors === 'function') reapplyAllNoteAnchors();
            if (typeof reapplyAllHighlights === 'function') reapplyAllHighlights();

            console.log('页面加载完成，开始初始化');
            console.log('文档高度:', document.documentElement.scrollHeight, '视口高度:', window.innerHeight);

            // 初始化缩略图导航
            setTimeout(() => {{
                initMinimap();
            }}, 300);

            // 生成章节目录
            setTimeout(() => {{
                generateTOC();
            }}, 500);

            // 加载书签状态
            loadBookmark();
            
            // 初始化语音功能
            initSpeech();
            
            // 初始化进度同步设置
            updateProgressSyncUI();
            
            // 3秒后自动隐藏帮助看板和工具栏
            setTimeout(() => {{
                // 隐藏帮助看板
                toggleKeyboardHint()
                
                // 隐藏工具栏
                toggleToolbar();
            }}, 3000);
            
            // 初始化 toolbar-toggle-container 的位置
            updateToolbarTogglePosition();

            // 初始化字体设置状态
            if (currentSettings['font_weight'] === 'bold') {{
                document.getElementById('boldBtn').classList.add('active');
            }}
            if (currentSettings['font_style'] === 'italic') {{
                document.getElementById('italicBtn').classList.add('active');
            }}
            if (currentSettings['text_decoration'] === 'underline') {{
                document.getElementById('underlineBtn').classList.add('active');
            }}
            
            // 初始化夜间模式状态
            const prefersDark = window.matchMedia('(prefers-color-scheme: dark)').matches;
            // 注意：不要在这里自动切换主题，因为loadSettings()已经处理了主题加载
            // 只有在没有保存设置的情况下才使用系统主题偏好
            if (!localStorage.getItem('readerSettings') && prefersDark && !isNightMode) {{
                // 检查当前设置是否已经是深色主题，如果不是才切换
                if (currentSettings.background !== themes['dark'].background) {{
                    toggleNightMode();
                }}
            }}
            
            // 加载翻页设置
            const savedPageEffect = localStorage.getItem('pageEffect') || 'none';
            const savedAutoPageTurn = localStorage.getItem('autoPageTurnInterval') || '0';
            
            document.getElementById('pageEffectSelect').value = savedPageEffect;
            document.getElementById('autoPageTurnSelect').value = savedAutoPageTurn;
            
            pageEffect = savedPageEffect;
            autoPageTurnInterval = parseInt(savedAutoPageTurn);

            // 延迟加载进度，等待内容完全渲染
            setTimeout(() => {{
                console.log('延迟加载进度开始，文档高度:', document.documentElement.scrollHeight);
                
                // 检查是否需要恢复翻页模式
                const savedPaginationMode = localStorage.getItem('paginationMode');
                
                if (savedPaginationMode === 'true') {{
                    // 先切换到翻页模式，然后加载进度
                    setTimeout(() => {{
                        if (isPaginationMode) {{
                            // 确保页面已经分页完成后再加载进度
                            if (pages && pages.length > 0) {{
                                // 翻页模式下，从后端加载进度并跳转到对应页面
                                loadPaginationProgress();
                            }} else {{
                                // 如果页面还未分页，等待分页完成后再加载进度
                                setTimeout(() => {{
                                    if (pages && pages.length > 0) {{
                                        loadPaginationProgress();
                                    }} else {{
                                        console.log('页面分页失败，使用滚动模式加载进度');
                                        loadProgress();
                                    }}
                                }}, 1000);
                            }}
                        }} else {{
                            console.log('翻页模式未正确激活，使用滚动模式加载进度');
                            loadProgress();
                        }}
                    }}, 500);
                }} else {{
                    // 滚动模式下，正常加载进度
                    loadBookProgress();
                }}

                // 延迟取消冷却标记,允许正常自动保存
                setTimeout(() => {{
                    isPageLoading = false;
                    console.log('页面加载冷却结束,允许正常自动保存');
                }}, pageLoadCooldown);
            }}, 1000);

            // 启动阅读统计定时器
            readingTimer = setInterval(updateReadingStats, 1000);
            
            // 启动增强阅读统计定时器（降频，避免持续 DOM 操作）
            setInterval(updateEnhancedReadingStats, 30000);
        }};
        
        // 进度同步相关函数
        function toggleProgressSync() {{
            const panel = document.getElementById('progressSyncPanel');
            if (panel.style.display === 'none') {{
                panel.style.display = 'block';
                updateProgressSyncUI();
            }} else {{
                panel.style.display = 'none';
            }}
        }}
        
        function toggleProgressSyncEnabled() {{
            progressSyncEnabled = !progressSyncEnabled;
            localStorage.setItem('progressSyncEnabled', progressSyncEnabled.toString());
            updateProgressSyncUI();
            showNotification(progressSyncEnabled ? '已启用进度同步' : '已禁用进度同步');
        }}
        
        function updateProgressSyncUI() {{
            // 确保变量已初始化
            if (typeof progressSyncEnabled === 'undefined') {{
                progressSyncEnabled = localStorage.getItem('progressSyncEnabled') === 'true';
            }}
            if (typeof isBackendOnline === 'undefined') {{
                isBackendOnline = SAVE_PROGRESS_URL ? true : false;
            }}
            if (typeof syncInterval === 'undefined') {{
                syncInterval = parseInt(localStorage.getItem('syncInterval') || '7200000');
            }}
            if (typeof lastSyncTime === 'undefined') {{
                lastSyncTime = localStorage.getItem('lastSyncTime') || null;
            }}
            
            const toggle = document.getElementById('progressSyncToggle');
            const statusText = document.getElementById('syncStatusText');
            const lastSyncTimeEl = document.getElementById('lastSyncTime');
            const syncIntervalSelect = document.getElementById('syncIntervalSelect');
            
            if (toggle) {{
                toggle.textContent = progressSyncEnabled ? '禁用' : '启用';
                toggle.classList.toggle('active', progressSyncEnabled);
            }}
            
            if (statusText) {{
                statusText.textContent = isBackendOnline ? '已连接' : '未连接';
            }}
            
            if (lastSyncTimeEl) {{
                if (lastSyncTime) {{
                    const date = new Date(parseInt(lastSyncTime));
                    lastSyncTimeEl.textContent = date.toLocaleString();
                }} else {{
                    lastSyncTimeEl.textContent = '从未同步';
                }}
            }}
            
            if (syncIntervalSelect) {{
                syncIntervalSelect.value = syncInterval.toString();
            }}
        }}
        
        function changeSyncInterval(value) {{
            syncInterval = parseInt(value);
            localStorage.setItem('syncInterval', syncInterval.toString());
            showNotification('同步间隔已更新');
        }}
        
        function manualSync() {{
            console.log('手动同步进度');
            console.log('进度同步启用状态:', progressSyncEnabled);
            console.log('后端连接状态:', isBackendOnline);
            console.log('SAVE_PROGRESS_URL:', SAVE_PROGRESS_URL);
            console.log('BOOK_ID:', BOOK_ID);
            
            if (!progressSyncEnabled) {{
                console.log('进度同步未启用');
                showNotification('请先启用进度同步');
                return;
            }}
            
            // 检查后端是否在线
            if (!isBackendOnline) {{
                showNotification('后端未连接，正在尝试重新连接...');
                // 尝试重新检查后端状态
                checkBackendStatus().then(async isOnline => {{
                    if (isOnline) {{
                        showNotification('后端已重新连接，正在同步...');
                        // 如果重新检查后发现在线，自动执行同步
                        setTimeout(() => manualSync(), 500);
                    }} else {{
                        showNotification('无法连接到后端服务器');
                    }}
                }});
                return;
            }}
            
            if (SAVE_PROGRESS_URL) {{
                const scrollTop = window.scrollY;
                const scrollHeight = document.documentElement.scrollHeight || document.body.scrollHeight;
                const clientHeight = window.innerHeight;
                const scrollableHeight = Math.max(scrollHeight - clientHeight, 1);
                const progress = (scrollTop / scrollableHeight) * 100;
                const progressDecimal = progress / 100;
                
                const content = document.getElementById('content');
                let word_count = 0;
                if (content) {{
                    word_count = content.textContent.replace(/\\s+/g, '').length;
                }}
                
                const data = {{
                    progress: progressDecimal.toFixed(15),
                    scrollTop: scrollTop,
                    scrollHeight: scrollHeight,
                    current_page: Math.floor(progressDecimal * 100),
                    total_pages: 100,
                    word_count: word_count,
                    timestamp: Date.now()
                }};
                
                console.log('手动同步 - 发送数据:', data);
                // 对BOOK_ID进行URL编码，避免非ASCII字符
                const encodedBookId = encodeURIComponent(PROGRESS_BOOK_KEY);
                fetch(SAVE_PROGRESS_URL, {{
                    method: 'POST',
                    headers: {{
                        'Content-Type': 'application/json',
                        'X-Book-ID': encodedBookId,
                        'X-API-Key': READER_SECRET
                    }},
                    body: JSON.stringify(data)
                }}).then(response => {{
                    if (response.ok) {{
                        lastSyncTime = Date.now().toString();
                        localStorage.setItem('lastSyncTime', lastSyncTime);
                        updateProgressSyncUI();
                        showNotification('同步成功');
                    }} else {{
                        response.json().then(function(d) {{
                            showNotification('同步失败: ' + ((d && d.error) || ('状态码 ' + response.status)));
                        }}).catch(function() {{
                            showNotification('同步失败 (状态码 ' + response.status + ')');
                        }});
                    }}
                }}).catch(err => {{
                    showNotification('同步失败: ' + err.message);
                }});
            }} else {{
                showNotification('后端未连接，无法同步');
            }}
        }}
        
        // 文件导入相关函数
        function toggleFileImport() {{
            const panel = document.getElementById('fileImportPanel');
            if (panel.style.display === 'none') {{
                panel.style.display = 'block';
                // 延迟初始化拖放区域，确保DOM完全渲染
                setTimeout(() => {{
                    initDropZone();
                }}, 100);
            }} else {{
                panel.style.display = 'none';
            }}
        }}
        
        // 初始化拖放区域
        function initDropZone() {{
            const dropZone = document.getElementById('dropZone');
            if (!dropZone) return;
            
            // 移除可能存在的事件监听器
            ['dragenter', 'dragover', 'dragleave', 'drop'].forEach(eventName => {{
                dropZone.removeEventListener(eventName, preventDefaults);
                document.body.removeEventListener(eventName, preventDefaults);
                dropZone.removeEventListener(eventName, highlight);
                dropZone.removeEventListener(eventName, unhighlight);
                dropZone.removeEventListener(eventName, handleDrop);
            }});
            
            // 防止默认的拖放行为
            ['dragenter', 'dragover', 'dragleave', 'drop'].forEach(eventName => {{
                dropZone.addEventListener(eventName, preventDefaults, false);
                document.body.addEventListener(eventName, preventDefaults, false);
            }});
            
            // 添加拖放事件监听器
            ['dragenter', 'dragover'].forEach(eventName => {{
                dropZone.addEventListener(eventName, highlight, false);
            }});
            
            ['dragleave', 'drop'].forEach(eventName => {{
                dropZone.addEventListener(eventName, unhighlight, false);
            }});
            
            // 处理文件拖放
            dropZone.addEventListener('drop', handleDrop, false);
            
            console.log('拖放区域已初始化');
        }}
        
        // 防止默认行为
        function preventDefaults(e) {{
            e.preventDefault();
            e.stopPropagation();
        }}
        
        // 高亮拖放区域
        function highlight(e) {{
            console.log('拖放区域高亮');
            const dropZone = document.getElementById('dropZone');
            if (dropZone) {{
                dropZone.classList.add('dragover');
            }}
        }}
        
        // 取消高亮
        function unhighlight(e) {{
            console.log('拖放区域取消高亮');
            const dropZone = document.getElementById('dropZone');
            if (dropZone) {{
                dropZone.classList.remove('dragover');
            }}
        }}
        
        // 处理文件拖放
        function handleDrop(e) {{
            console.log('拖放事件触发');
            const dt = e.dataTransfer;
            const files = dt.files;
            
            console.log('拖放了 ' + files.length + ' 个文件');
            
            if (files.length > 0) {{
                // 处理第一个文件
                console.log('处理文件: ' + files[0].name);
                handleDroppedFile(files[0]);
            }} else {{
                console.log('没有检测到文件');
            }}
        }}
        
        
        
        // 处理拖放的文件
        function handleDroppedFile(file) {{
            // 检查文件类型
            const fileName = file.name.toLowerCase();
            const allowedTypes = ['.txt', '.html', '.htm', '.md', '.pdf', '.epub', '.mobi', '.azw', '.azw3'];
            
            const isValidType = allowedTypes.some(type => fileName.endsWith(type));
            
            if (!isValidType) {{
                showNotification('不支持的文件类型，请选择 .txt, .html, .htm, .md, .pdf, .epub, .mobi, .azw 或 .azw3 文件');
                return;
            }}
            
            // 设置选中的文件
            selectedFile = file;
            const fileTitle = document.getElementById('fileTitle');
            const filePreview = document.getElementById('filePreview');
            
            // 自动填充标题
            if (fileTitle && !fileTitle.value) {{
                fileTitle.value = file.name.replace(/\\.[^/.]+$/, '');
            }}
            
            // 检查是否为二进制电子书格式
            const isBinaryFormat = ['.pdf', '.epub', '.mobi', '.azw', '.azw3'].some(type => fileName.endsWith(type));
            
            // 读取并预览文件
            const reader = new FileReader();
            reader.onload = function(e) {{
                fileContent = e.target.result;
                
                if (isBinaryFormat) {{
                    // 对于二进制格式，只显示文件信息
                    if (filePreview) {{
                                                filePreview.innerHTML = '<div style="padding: 10px; background: rgba(100, 149, 237, 0.1); border-radius: 4px; border-left: 4px solid rgba(100, 149, 237, 0.6);">' +
                                    '<h4 style="margin: 0 0 10px 0; color: ' + currentSettings.title + ';">电子书文件</h4>' +
                                    '<p style="margin: 5px 0;"><strong>文件名：</strong>' + file.name + '</p>' +
                                    '<p style="margin: 5px 0;"><strong>文件大小：</strong>' + (file.size / 1024 / 1024).toFixed(2) + ' MB</p>' +
                                    '<p style="margin: 5px 0;"><strong>文件类型：</strong>' + fileName.substring(fileName.lastIndexOf('.')) + '</p>' +
                                    '<p style="margin: 10px 0; color: #666; font-size: 12px;">此文件将在后端进行解析处理</p>' +
                                '</div>';
                    }}
                }} else {{
                    // 对于文本格式，显示内容预览
                    let preview = fileContent;
                    if (preview.length > 1000) {{
                        preview = preview.substring(0, 1000) + '...';
                    }}
                    
                    // 转换HTML特殊字符
                    preview = preview.replace(/</g, '&lt;').replace(/>/g, '&gt;');
                    
                    if (filePreview) {{
                        filePreview.innerHTML = '<pre style="white-space: pre-wrap; font-family: monospace; font-size: 12px;">' + preview + '</pre>';
                    }}
                }}
                
                showNotification('已加载文件：' + file.name);
            }};
            
            reader.onerror = function() {{
                showNotification('文件读取失败');
                if (filePreview) {{
                    filePreview.innerHTML = '<p style="color: red;">文件读取失败</p>';
                }}
            }};
            
            reader.readAsText(file, 'utf-8');
        }}
        
        // 从书库添加书籍（关闭书库面板，打开文件导入面板）
        function addBookFromLibrary() {{
            // 关闭书库面板
            const libraryPanel = document.getElementById('bookLibraryPanel');
            if (libraryPanel) {{
                libraryPanel.style.display = 'none';
            }}
            
            // 打开文件导入面板
            const importPanel = document.getElementById('fileImportPanel');
            if (importPanel) {{
                importPanel.style.display = 'block';
            }}
        }}
        
        function handleFileSelect(event) {{
            const file = event.target.files[0];
            if (!file) return;
            
            selectedFile = file;
            const fileTitle = document.getElementById('fileTitle');
            const filePreview = document.getElementById('filePreview');
            
            // 自动填充标题
            if (fileTitle && !fileTitle.value) {{
                fileTitle.value = file.name.replace(/\\.[^/.]+$/, '');
            }}
            
            // 读取并预览文件
            const reader = new FileReader();
            reader.onload = function(e) {{
                fileContent = e.target.result;
                
                // 限制预览长度
                let preview = fileContent;
                if (preview.length > 1000) {{
                    preview = preview.substring(0, 1000) + '...';
                }}
                
                // 转换HTML特殊字符
                preview = preview.replace(/</g, '&lt;').replace(/>/g, '&gt;');
                
                if (filePreview) {{
                    filePreview.innerHTML = '<pre style="white-space: pre-wrap; font-family: monospace; font-size: 12px;">' + preview + '</pre>';
                }}
            }};
            
            reader.onerror = function() {{
                showNotification('文件读取失败');
                if (filePreview) {{
                    filePreview.innerHTML = '<p style="color: red;">文件读取失败</p>';
                }}
            }};
            
            reader.readAsText(file, 'utf-8');
        }}

        async function importFile() {{
            if (!selectedFile || !fileContent) {{
                showNotification('请先选择文件');
                return;
            }}
            
            const titleInput = document.getElementById('fileTitle');
            const title = titleInput && titleInput.value ? titleInput.value : selectedFile.name;
            
            // 处理文件内容
            let processedContent = fileContent;
            
            // 根据文件类型处理
            const fileName = selectedFile.name.toLowerCase();
            const isBinaryFormat = ['.pdf', '.epub', '.mobi', '.azw', '.azw3'].some(type => fileName.endsWith(type));
            
            if (isBinaryFormat) {{
                // 对于二进制电子书格式，显示等待处理的提示
                processedContent = '<div style="text-align: center; padding: 50px 20px; color: ' + currentSettings.text + ';">' +
                        '<div style="font-size: 48px; margin-bottom: 20px;">📚</div>' +
                        '<h2 style="color: ' + currentSettings.title + '; margin-bottom: 15px;">' + title + '</h2>' +
                        '<p style="margin-bottom: 10px;">正在处理电子书文件...</p>' +
                        '<p style="font-size: 14px; color: rgba(128, 128, 128, 0.7);">' +
                            '文件类型：' + fileName.substring(fileName.lastIndexOf('.')) + '<br>' +
                            '文件大小：' + (selectedFile.size / 1024 / 1024).toFixed(2) + ' MB' +
                        '</p>' +
                        '<div style="margin-top: 30px; padding: 15px; background: rgba(128, 128, 128, 0.1); border-radius: 8px; text-align: left; max-width: 400px; margin-left: auto; margin-right: auto;">' +
                            '<p style="margin: 5px 0; font-size: 12px;">💡 此电子书文件需要后端解析服务进行处理</p>' +
                            '<p style="margin: 5px 0; font-size: 12px;">📖 支持的格式：PDF、EPUB、MOBI、AZW、AZW3</p>' +
                        '</div>' +
                    '</div>';
            }} else if (fileName.endsWith('.txt')) {{
                // TXT文件：转换为HTML段落
                const paragraphs = fileContent.split('\\n');
                processedContent = '';
                paragraphs.forEach(para => {{
                    para = para.trim();
                    if (para) {{
                        processedContent += '<p>' + para + '</p>';
                    }}
                }});
            }} else if (fileName.endsWith('.html') || fileName.endsWith('.htm')) {{
                // HTML文件：直接使用
                processedContent = fileContent;
            }} else if (fileName.endsWith('.md')) {{
                // 简单的Markdown处理
                const lines = fileContent.split('\\n');
                processedContent = '';
                lines.forEach(line => {{
                    line = line.trim();
                    if (!line) return;
                    
                    if (line.startsWith('# ')) {{
                        processedContent += '<h1>' + line.substring(2) + '</h1>';
                    }} else if (line.startsWith('## ')) {{
                        processedContent += '<h2>' + line.substring(3) + '</h2>';
                    }} else if (line.startsWith('### ')) {{
                        processedContent += '<h3>' + line.substring(4) + '</h3>';
                    }} else {{
                        processedContent += '<p>' + line + '</p>';
                    }}
                }});
            }}
            
            // 添加到导入书籍列表
            const bookId = Date.now().toString();
            const bookInfo = {{
                id: bookId,
                title: title,
                fileName: selectedFile.name,
                importTime: Date.now(),
                lastReadTime: null,
                isLoaded: true, // 标记为已加载
                isBinary: isBinaryFormat,
                fileSize: selectedFile.size,
                fileType: fileName.substring(fileName.lastIndexOf('.')),
                categories: classifyCategoriesLocally(title, '', fileContent)
            }};

            // 保存书籍内容到 IndexedDB
            try {{
                await IndexedDBUtils.saveBookContentWithRetry(bookId, processedContent);
                console.log('书籍内容已保存到 IndexedDB:', title);
            }} catch (error) {{
                console.error('保存书籍内容到 IndexedDB 失败:', error);
                showNotification('保存书籍失败，请重试');
                return;
            }}

            importedBooks.unshift(bookInfo);
            await saveImportedBooksToStorage();
            
            // 添加到阅读历史
            addToReadingHistory(title, 'imported', bookInfo.id);
            
            // 更新内容显示
            const contentEl = document.getElementById('content');
            if (contentEl) {{
                contentEl.innerHTML = processedContent;
            }}
            
            // 更新页面标题
            document.title = title + ' - 浏览器阅读器';
            
            // 关闭面板并重置
            toggleFileImport();
            document.getElementById('fileInput').value = '';
            document.getElementById('fileTitle').value = '';
            document.getElementById('filePreview').innerHTML = '<p style="color: #666;">请选择文件进行预览</p>';
            selectedFile = null;
            fileContent = null;
            
            showNotification(typeof t === 'function' ? t('browser_reader.file_imported', {{title: title}}) : ('已导入文件：' + title));
            
            // 如果书库面板当前是打开的，更新书库显示
            const libraryPanel = document.getElementById('bookLibraryPanel');
            if (libraryPanel && libraryPanel.style.display !== 'none') {{
                loadBookLibrary();
            }}
        }}
        
        // 书库按钮统一回到书库首页：网络版走 /，离线版走生成的内嵌书库页
        function openBookLibrary() {{
            /* 嵌入统一 App Shell（iframe）时，绝不能在本页用 location.href 导航：
               那会把 iframe 跳成裸书库页，导致“URL 变 #view=library 但阅读正文还在、
               工具栏消失”的错乱。应通知父页面用 showLibrary 切回书库视图。 */
            try {{
                if (window.parent && window.parent !== window) {{
                    window.parent.postMessage({{ source: 'br-reader', type: 'go-library' }}, '*');
                    return;
                }}
            }} catch (e) {{}}
            try {{
                if (location.protocol === 'http:' || location.protocol === 'https:') {{
                    const u = new URL(location.href);
                    const secret = u.searchParams.get('key') || '';
                    location.href = '/' + (secret ? '?key=' + encodeURIComponent(secret) : '');
                    return;
                }}
                if (location.protocol === 'file:') {{
                    const library = window.__BR_OFFLINE_LIBRARY_URL__ || '';
                    if (library) {{ location.href = library; return; }}
                }}
            }} catch (e) {{}}
            /* 老版本离线页没有内嵌书库地址时回退到页内面板 */
            toggleBookLibrary();
        }}

        // 书库相关函数
        function toggleBookLibrary() {{
            const panel = document.getElementById('bookLibraryPanel');
            if (panel.style.display === 'none') {{
                panel.style.display = 'block';
                loadBookLibrary();
            }} else {{
                panel.style.display = 'none';
                stopImportRefresh();
            }}
        }}
        
        /* ---------- 查看文件（对应终端阅读器 o 键） ---------- */
        function showFileView() {{
            const modal = document.getElementById('fileViewModal');
            if (!modal) return;
            const path = BOOK_FILE_PATH || '';
            const name = path ? path.split(/[\\/]/).pop() : (BOOK || '');
            const ext = name.indexOf('.') >= 0 ? name.split('.').pop().toUpperCase() : '未知';
            document.getElementById('fileViewName').textContent = name;
            document.getElementById('fileViewPath').textContent = path || t('browser_reader.view_file_no_path');
            let sizeText = t('browser_reader.view_file_unknown');
            if (path) {{
                try {{
                    // 通过进度同步服务器获取文件大小（若可用）
                    const size = (typeof getFileSizeFromServer === 'function') ? getFileSizeFromServer() : null;
                    sizeText = size != null ? formatFileSize(size) : t('browser_reader.view_file_unknown');
                }} catch (e) {{ sizeText = t('browser_reader.view_file_unknown'); }}
            }}
            document.getElementById('fileViewSize').textContent = sizeText;
            document.getElementById('fileViewFormat').textContent = ext;
            modal.style.display = 'block';
        }}
        
        function closeFileView() {{
            const modal = document.getElementById('fileViewModal');
            if (modal) modal.style.display = 'none';
        }}
        
        function txtFilenameFromDisposition(cd) {{
            const marker = "filename*=UTF-8''";
            const i = (cd || '').indexOf(marker);
            if (i < 0) return '';
            const raw = cd.slice(i + marker.length).split(';')[0].trim();
            try {{ return decodeURIComponent(raw); }} catch (e) {{ return ''; }}
        }}

        // 局域网版：通过后端把当前书导出为 TXT 并触发浏览器下载，
        // 手机在离开局域网前下载后即可用系统文本阅读器继续看。
        function downloadBookAsTxt() {{
            if (!window.__BR_LAN_DOWNLOAD__) {{
                showNotification(t('browser_reader.download_lan_only'));
                return;
            }}
            const bookKey = (typeof window !== 'undefined' && window.__BR_BOOK_KEY__) || '';
            if (!bookKey) {{ showNotification(t('browser_reader.view_file_no_path')); return; }}
            let base = window.__BR_API_BASE__ || '';
            if (!base && typeof SAVE_PROGRESS_URL !== 'undefined' && SAVE_PROGRESS_URL) {{
                base = SAVE_PROGRESS_URL.replace(/\\/save_progress$/, '');
            }}
            base = String(base).replace(/\\/+$/, '');
            if (!base) {{ showNotification(t('browser_reader.download_failed')); return; }}
            let key = '';
            try {{ key = localStorage.getItem('br_api_secret') || READER_SECRET || ''; }} catch (e) {{ key = READER_SECRET || ''; }}
            const headers = {{}};
            if (key) headers['X-API-Key'] = key;
            const btn = document.getElementById('downloadBookBtn');
            if (btn) btn.disabled = true;
            showNotification(t('browser_reader.downloading'));
            const downloadQuery = 'book=' + encodeURIComponent(bookKey);
            fetch(base + '/download_book?' + downloadQuery, {{ headers: headers, cache: 'no-store' }})
                .then(function (r) {{
                    if (!r.ok) {{ throw new Error('HTTP ' + r.status); }}
                    return r.blob().then(function (blob) {{
                        return {{ blob: blob, cd: r.headers.get('Content-Disposition') || '' }};
                    }});
                }})
                .then(function (res) {{
                    const a = document.createElement('a');
                    const url = URL.createObjectURL(res.blob);
                    a.href = url;
                    a.download = txtFilenameFromDisposition(res.cd)
                        || ((document.title || 'book').replace(/[:*?"<>|]/g, '_') + '.txt');
                    document.body.appendChild(a);
                    a.click();
                    document.body.removeChild(a);
                    setTimeout(function () {{ URL.revokeObjectURL(url); }}, 2000);
                    showNotification(t('browser_reader.download_done'));
                }})
                .catch(function (e) {{ showNotification(t('browser_reader.download_failed') + ': ' + e.message); }})
                .finally(function () {{ if (btn) btn.disabled = false; }});
        }}

        function downloadCurrentFile() {{
            if (window.__BR_LAN_DOWNLOAD__) {{ downloadBookAsTxt(); return; }}
            showNotification(t('browser_reader.view_file_cannot_open'));
        }}
        
        function formatFileSize(bytes) {{
            if (!bytes && bytes !== 0) return t('browser_reader.view_file_unknown');
            if (bytes < 1024) return bytes + ' B';
            if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
            return (bytes / 1024 / 1024).toFixed(2) + ' MB';
        }}
        
        /* ---------- 生词本（对应终端阅读器 w 键） ---------- */
        function getVocabKey() {{
            return 'reader_vocabulary_' + BOOK_ID;
        }}
        
        // 仅读取本地缓存（不触发后端同步），供内部合并使用
        function loadVocabularyLocal() {{
            try {{ return JSON.parse(localStorage.getItem(getVocabKey()) || '[]'); }} catch (e) {{ return []; }}
        }}

        function loadVocabulary() {{
            // 同步返回本地缓存（保证即时可用），并后台与后端单词本同步
            try {{ syncVocabFromServer(); }} catch (e) {{}}
            return loadVocabularyLocal();
        }}

        // 与后端 VocabularyManager（与终端阅读器共用同一 SQLite）同步单词本
        var _vocabSyncing = false;
        function syncVocabFromServer() {{
            if (typeof window.apiGet !== 'function' || _vocabSyncing) return;
            var bookId = (typeof BOOK_FILE_PATH !== 'undefined' && BOOK_FILE_PATH) ? BOOK_FILE_PATH : BOOK_ID;
            if (!bookId) return;
            _vocabSyncing = true;
            window.apiGet('/load_vocab?book_id=' + encodeURIComponent(bookId)).then(function (res) {{
                _vocabSyncing = false;
                if (!res || !res.success || !Array.isArray(res.words)) return;
                var local = loadVocabularyLocal();
                var seen = {{}};
                local.forEach(function (v) {{ seen[v.word] = true; }});
                res.words.forEach(function (w) {{
                    if (!seen[w.word]) {{
                        local.unshift({{
                            word: w.word,
                            translation: w.translation || '',
                            context: w.context || '',
                            position: w.position || 0,
                            time: w.created_at || ''
                        }});
                        seen[w.word] = true;
                    }}
                }});
                saveVocabulary(local);
                updateVocabList();
            }}).catch(function () {{ _vocabSyncing = false; }});
        }}
        
        function saveVocabulary(list) {{
            try {{ localStorage.setItem(getVocabKey(), JSON.stringify(list)); }} catch (e) {{}}
        }}
        
        // 核心：加入生词本（word 必填，translation 可选，来自翻译结果）
        function addVocabCore(word, translation) {{
            word = (word || '').trim();
            if (!word) {{ showNotification(t('browser_reader.vocab_empty')); return; }}
            if (word.length > 40) word = word.substring(0, 40);
            const list = loadVocabulary();
            if (list.some(function (v) {{ return v.word === word; }})) {{
                showNotification(t('browser_reader.vocab_exists'));
                return;
            }}
            list.unshift({{
                word: word,
                translation: translation || '',
                context: word,
                position: Math.floor(window.scrollY),
                time: new Date().toLocaleString()
            }});
            saveVocabulary(list);
            updateVocabList();
            showNotification(t('browser_reader.vocab_added'));
            // 同时写入后端单词本（与终端阅读器共用 VocabularyManager，book_id 用书籍绝对路径保持一致）
            try {{
                var bookId = (typeof BOOK_FILE_PATH !== 'undefined' && BOOK_FILE_PATH) ? BOOK_FILE_PATH : BOOK_ID;
                window.apiPost('/save_vocab', {{
                    word: word,
                    translation: translation || '',
                    context: word,
                    position: 0,
                    book_id: bookId
                }}, 'vocab', 'word:' + bookId + ':' + word);
            }} catch (e) {{}}
        }}

        // 从划词工具条的「生词」按钮添加（仅原文，无译文）
        function addVocabFromSelection(txt) {{
            addVocabCore(txt, '');
        }}

        // 从翻译气泡添加（原文 + 译文），由翻译气泡内的闭包传入具体值
        function addVocabFromTranslation(word, translation) {{
            addVocabCore(word || '', translation || '');
        }}
        
        function deleteVocab(index) {{
            const list = loadVocabularyLocal();
            if (index >= 0 && index < list.length) {{
                list.splice(index, 1);
                saveVocabulary(list);
                updateVocabList();
            }}
        }}
        
        // 确保全局 escapeHtml 可用（部分环境下它定义在局部作用域，导致全局调用失败）
        var escapeHtml = (typeof escapeHtml !== 'undefined') ? escapeHtml : function(s) {{
            return String(s).replace(/[&<>"']/g, function(c) {{ return {{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]; }});
        }};

        function updateVocabList() {{
            const listEl = document.getElementById('vocabList');
            if (!listEl) return;
            const list = loadVocabularyLocal();
            if (list.length === 0) {{
                listEl.innerHTML = '<div class="vocab-empty">' + t('browser_reader.vocab_empty_list') + '</div>';
                return;
            }}
            listEl.innerHTML = '';
            list.forEach(function (v, idx) {{
                const item = document.createElement('div');
                item.className = 'vocab-item';
                const meta = (v.time ? ('<div class="vocab-meta">' + escapeHtml(v.time) + '</div>') : '') +
                    (v.translation ? ('<div class="vocab-trans">' + escapeHtml(v.translation) + '</div>') : '');
                item.innerHTML = '<div class="vocab-word">' + escapeHtml(v.word) + '</div>' + meta +
                    '<button class="vocab-del" onclick="deleteVocab(' + idx + ')">✕</button>';
                listEl.appendChild(item);
            }});
        }}
        
        function toggleVocabPanel() {{
            const panel = document.getElementById('vocabPanel');
            if (!panel) return;
            if (panel.classList.contains('show')) {{
                panel.classList.remove('show');
            }} else {{
                // 打开时与后端单词本（终端阅读器共用）同步，确保看到所有来源的词
                try {{ syncVocabFromServer(); }} catch (e) {{}}
                updateVocabList();
                panel.classList.add('show');
            }}
        }}
        
        function switchLibraryTab(tab) {{
            const tabs = ['history', 'imported', 'api'];
            tabs.forEach(t => {{
                const el = document.getElementById(t + 'Tab');
                if (el) el.style.display = (t === tab) ? 'block' : 'none';
            }});
            const btns = document.querySelectorAll('.library-tabs .tab-btn');
            btns.forEach(b => b.classList.toggle('active', b.getAttribute('data-tab') === tab));
            if (tab === 'history') loadReadingHistory();
            else if (tab === 'imported') loadImportedBooks();
            else if (tab === 'api') loadApiBooks();
        }}

        // 后端书库（API）加载与渲染
        let apiPage = 1;
        const API_PS = 60;
        let _apiCategoriesLoaded = false;
        function loadApiCategories() {{
            if (_apiCategoriesLoaded || !window.brSync || !window.brSync.api) return;
            window.brSync.api('GET', '/api/distinct?collection=books&field=categories').then(function (r) {{
                if (r.status !== 200 || !r.data || !r.data.values) return;
                const sel = document.getElementById('apiCategoryFilter');
                if (!sel) return;
                const current = Array.from(sel.selectedOptions || []).map(function (o) {{ return o.value; }});
                sel.innerHTML = '';
                r.data.values.forEach(function (name) {{
                    const opt = document.createElement('option');
                    opt.value = name;
                    opt.textContent = (name === '__no_category__') ? '无分类' : name;
                    opt.selected = current.indexOf(name) >= 0;
                    sel.appendChild(opt);
                }});
                _apiCategoriesLoaded = true;
            }}).catch(function () {{}});
        }}
        let apiAdvancedFilter = null;
        function apiSetRadio(name, value) {{
            const inputs = document.getElementsByName(name);
            for (const input of inputs) {{
                if (input.value === value) {{ input.checked = true; }}
            }}
        }}
        function apiGetRadio(name) {{
            const inputs = document.getElementsByName(name);
            for (const input of inputs) {{
                if (input.checked) {{ return input.value; }}
            }}
            return 'any';
        }}
        function apiFillFilterCategories(callback) {{
            if (!window.brSync || !window.brSync.api) {{ if (callback) callback(); return; }}
            window.brSync.api('GET', '/api/distinct?collection=books&field=categories').then(function (r) {{
                const sel = document.getElementById('apiFilterCategories');
                if (sel && r.status === 200 && r.data && r.data.values) {{
                    const current = (apiAdvancedFilter && apiAdvancedFilter.categories) || [];
                    sel.innerHTML = '';
                    r.data.values.forEach(function (name) {{
                        const opt = document.createElement('option');
                        opt.value = name;
                        opt.textContent = (name === '__no_category__') ? '无分类' : name;
                        opt.selected = current.indexOf(name) >= 0;
                        sel.appendChild(opt);
                    }});
                }}
                if (callback) callback();
            }}).catch(function () {{ if (callback) callback(); }});
        }}
        function openApiFilter() {{
            const f = apiAdvancedFilter || {{}};
            apiSetRadio('apiAuthor', f.author || 'any');
            apiSetRadio('apiTags', f.tags || 'any');
            apiSetRadio('apiFile', f.file || 'any');
            apiSetRadio('apiPinyin', f.pinyin || 'any');
            document.getElementById('apiFilterSizeMin').value = f.size_min || '';
            document.getElementById('apiFilterSizeMax').value = f.size_max || '';
            document.getElementById('apiFilterAfter').value = f.added_after || '';
            document.getElementById('apiFilterBefore').value = f.added_before || '';
            apiFillFilterCategories(function () {{
                document.getElementById('apiFilterModal').style.display = 'flex';
            }});
        }}
        function closeApiFilter() {{
            const modal = document.getElementById('apiFilterModal');
            if (modal) {{ modal.style.display = 'none'; }}
        }}
        document.addEventListener('keydown', function (e) {{
            if (e.key === 'Escape') {{ closeApiFilter(); }}
        }});
        function resetApiFilter() {{
            apiAdvancedFilter = null;
            closeApiFilter();
            apiPage = 1;
            loadApiBooks();
        }}
        function applyApiFilter() {{
            const sel = document.getElementById('apiFilterCategories');
            const categories = sel ? Array.from(sel.selectedOptions || []).map(function (o) {{ return o.value; }}) : [];
            apiAdvancedFilter = {{
                categories: categories,
                author: apiGetRadio('apiAuthor'),
                tags: apiGetRadio('apiTags'),
                file: apiGetRadio('apiFile'),
                pinyin: apiGetRadio('apiPinyin'),
                size_min: document.getElementById('apiFilterSizeMin').value,
                size_max: document.getElementById('apiFilterSizeMax').value,
                added_after: document.getElementById('apiFilterAfter').value,
                added_before: document.getElementById('apiFilterBefore').value
            }};
            closeApiFilter();
            apiPage = 1;
            loadApiBooks();
        }}
        function appendApiFilterParams(url) {{
            const f = apiAdvancedFilter;
            if (!f) {{ return url; }}
            (f.categories || []).forEach(function (name) {{
                url += '&categories=' + encodeURIComponent(name);
            }});
            if (f.author === 'no') {{ url += '&no_author=1'; }}
            if (f.author === 'has') {{ url += '&has_author=1'; }}
            if (f.tags === 'no') {{ url += '&no_tags=1'; }}
            if (f.tags === 'has') {{ url += '&has_tags=1'; }}
            if (f.file === 'no') {{ url += '&no_file=1'; }}
            if (f.file === 'has') {{ url += '&file_exists=1'; }}
            if (f.pinyin === 'no') {{ url += '&no_pinyin=1'; }}
            if (f.pinyin === 'has') {{ url += '&has_pinyin=1'; }}
            if (f.size_min) {{ url += '&size_min=' + encodeURIComponent(f.size_min); }}
            if (f.size_max) {{ url += '&size_max=' + encodeURIComponent(f.size_max); }}
            if (f.added_after) {{ url += '&added_after=' + encodeURIComponent(f.added_after); }}
            if (f.added_before) {{ url += '&added_before=' + encodeURIComponent(f.added_before); }}
            return url;
        }}
        function loadApiBooks() {{
            const list = document.getElementById('apiBookList');
            if (!list) return;
            if (!window.brSync || !window.brSync.api) {{
                list.innerHTML = '<p style="color:#666;text-align:center;padding:20px;">同步模块未就绪，请稍后重试</p>';
                return;
            }}
            list.innerHTML = '<p style="color:#666;text-align:center;padding:20px;">加载中…</p>';
            loadApiCategories();
            const q = (document.getElementById('apiSearchInput') || {{}}).value || '';
            const sortSel = document.getElementById('apiSortSelect');
            const sort = sortSel ? sortSel.value : 'add_date desc';
            const sp = sort.split(' ');
            let url = '/api/books?page=' + apiPage + '&page_size=' + API_PS + '&q=' + encodeURIComponent(q) +
                '&sort=' + encodeURIComponent(sp[0]) + '&order=' + encodeURIComponent(sp[1] || 'desc');
            const catSel = document.getElementById('apiCategoryFilter');
            if (catSel) {{
                Array.from(catSel.selectedOptions || []).forEach(function (opt) {{
                    url += '&categories=' + encodeURIComponent(opt.value);
                }});
            }}
            url = appendApiFilterParams(url);
            window.brSync.api('GET', url).then(function (r) {{
                if (r.status === 200 && r.data && r.data.items) {{
                    renderApiBooks(r.data.items);
                    const info = document.getElementById('apiPageInfo');
                    if (info) info.textContent = '第 ' + apiPage + ' 页 / 共 ' + Math.max(1, Math.ceil((r.data.total || 0) / API_PS)) + ' 页 · ' + (r.data.total || 0) + ' 条';
                }} else if (r.status === 401) {{
                    list.innerHTML = '<p style="color:#e57373;text-align:center;padding:20px;">密钥错误/未授权，请在数据同步面板设置密钥</p>';
                }} else {{
                    list.innerHTML = '<p style="color:#666;text-align:center;padding:20px;">加载失败</p>';
                }}
            }}).catch(function () {{
                list.innerHTML = '<p style="color:#666;text-align:center;padding:20px;">接口不可用（使用本地缓存或稍后重试）</p>';
            }});
        }}
        function apiPrev() {{ if (apiPage > 1) {{ apiPage--; loadApiBooks(); }} }}
        function apiNext() {{ apiPage++; loadApiBooks(); }}

        let _apiListBound = false;
        function copyApiTitle(text) {{
            text = text == null ? '' : String(text);
            if (navigator.clipboard && navigator.clipboard.writeText) {{ navigator.clipboard.writeText(text).catch(function(){{}}); }}
            let t = document.getElementById('brSyncToast');
            if (!t) {{ t = document.createElement('div'); t.id = 'brSyncToast'; t.style.cssText = 'position:fixed;left:50%;top:20px;transform:translateX(-50%);background:#111827;color:#fff;padding:8px 14px;border-radius:8px;z-index:99999;font-size:13px;'; document.body.appendChild(t); }}
            t.textContent = '已复制：' + (text.length > 18 ? text.slice(0, 18) + '…' : text);
            t.style.display = 'block';
            clearTimeout(window.__apiCopyT);
            window.__apiCopyT = setTimeout(function() {{ t.style.display = 'none'; }}, 2200);
        }}
        function renderApiBooks(items) {{
            const list = document.getElementById('apiBookList');
            if (!list) return;
            if (!_apiListBound) {{
                _apiListBound = true;
                list.addEventListener('click', function (e) {{
                    const t = e.target.closest ? e.target.closest('.br-t') : null;
                    if (t) {{ copyApiTitle(t.getAttribute('data-copy') || t.textContent); return; }}
                    const row = e.target.closest ? e.target.closest('.book-item') : null;
                    if (row) {{ const k = row.getAttribute('data-book-key'); if (k && window.brSync && window.brSync.openBook) window.brSync.openBook(k); }}
                }});
            }}
            if (!items || !items.length) {{
                list.innerHTML = '<p style="color:#666;text-align:center;padding:20px;">书库暂无书籍</p>';
                return;
            }}
            list.innerHTML = '';
            items.forEach(function (it, i) {{
                const title = it.title || it.name || ('#' + (it.book_key || it.id));
                const catsFull = it.categories ? String(it.categories).split(',').map(function(x){{return x.trim();}}).filter(Boolean).join(' | ') : '';
                const catHtml = catsFull ? '<span title="' + escapeHtml(catsFull) + '">分类:' + escapeHtml(trunc(catsFull, 24)) + '</span>' : '';
                const sub = it.author ? ('作者: ' + it.author) : '';
                const metaHtml = [sub ? escapeHtml(sub) : '', catHtml].filter(Boolean).join(' · ');
                const idx = (apiPage - 1) * API_PS + i + 1;
                const row = document.createElement('div');
                row.className = 'book-item';
                row.style.cursor = 'pointer';
                row.setAttribute('data-book-key', it.book_key || '');
                row.innerHTML = '<span class="idx">' + idx + '</span>' +
                    '<div class="book-title br-t" data-copy="' + escapeHtml(title) + '" title="点击复制书名">' + escapeHtml(title) + '</div>' +
                    (metaHtml ? '<div class="book-meta">' + metaHtml + '</div>' : '');
                list.appendChild(row);
            }});
        }}

        function searchApiBooks() {{
            const btn = document.getElementById('clearApiSearchBtn');
            const inp = document.getElementById('apiSearchInput');
            if (btn && inp) btn.style.display = inp.value ? 'block' : 'none';
            apiPage = 1;
            loadApiBooks();
        }}

        function clearApiSearch() {{
            const inp = document.getElementById('apiSearchInput');
            const btn = document.getElementById('clearApiSearchBtn');
            if (inp) inp.value = '';
            if (btn) btn.style.display = 'none';
            apiPage = 1;
            loadApiBooks();
        }}
        
        // 搜索阅读历史
        function searchLibraryBooks() {{
            const searchInput = document.getElementById('librarySearchInput');
            const clearBtn = document.getElementById('clearSearchBtn');
            const term = (searchInput && searchInput.value || '').trim();
            if (clearBtn) clearBtn.style.display = term ? 'block' : 'none';
            historyPage = 1;
            loadReadingHistory();
        }}

        // 清除阅读历史搜索
        function clearLibrarySearch() {{
            const searchInput = document.getElementById('librarySearchInput');
            const clearBtn = document.getElementById('clearSearchBtn');
            if (searchInput) searchInput.value = '';
            if (clearBtn) clearBtn.style.display = 'none';
            historyPage = 1;
            loadReadingHistory();
        }}
        
        // 搜索导入书籍
        function searchImportedBooks() {{
            const searchInput = document.getElementById('importedSearchInput');
            const clearBtn = document.getElementById('clearImportedSearchBtn');
            const term = (searchInput && searchInput.value || '').trim();
            if (clearBtn) clearBtn.style.display = term ? 'block' : 'none';
            importedPage = 1;
            loadImportedBooks();
        }}

        // 清除导入书籍搜索
        function clearImportedSearch() {{
            const searchInput = document.getElementById('importedSearchInput');
            const clearBtn = document.getElementById('clearImportedSearchBtn');
            if (searchInput) searchInput.value = '';
            if (clearBtn) clearBtn.style.display = 'none';
            importedPage = 1;
            loadImportedBooks();
        }}
        
        function addToReadingHistory(title, type, bookId) {{
            const historyItem = {{
                id: Date.now().toString(),
                title: title,
                type: type, // 'file' or 'imported'
                bookId: bookId,
                readTime: Date.now(),
                progress: 0
            }};
            
            // 移除重复项（如果存在）
            readingHistory = readingHistory.filter(item => item.bookId !== bookId);
            
            // 添加到开头
            readingHistory.unshift(historyItem);
            
            // 限制历史记录数量
            if (readingHistory.length > 50) {{
                readingHistory = readingHistory.slice(0, 50);
            }}
            
            localStorage.setItem('readingHistory', JSON.stringify(readingHistory));
        }}
        
        let historyPage = 1;
        const HISTORY_PS = 30;
        function updateHistoryPager(total, totalPages) {{
            const info = document.getElementById('historyPageInfo');
            if (info) info.textContent = '第 ' + historyPage + ' 页 / 共 ' + totalPages + ' 页 · ' + total + ' 条';
        }}
        function historyPrev() {{ if (historyPage > 1) {{ historyPage--; loadReadingHistory(); }} }}
        function historyNext() {{ historyPage++; loadReadingHistory(); }}

        function loadReadingHistory() {{
            const historyList = document.getElementById('historyBookList');
            if (!historyList) return;

            if (readingHistory.length === 0) {{
                historyList.innerHTML = '<div class="empty-state">暂无阅读历史</div>';
                updateHistoryPager(0, 1);
                return;
            }}

            const _hInput = document.getElementById('librarySearchInput');
            const hterm = ((_hInput && _hInput.value) || '').toLowerCase().trim();
            const hfiltered = hterm
                ? readingHistory.filter(it => (it.title || '').toLowerCase().includes(hterm))
                : readingHistory;
            const htotal = hfiltered.length;
            const htotalPages = Math.max(1, Math.ceil(htotal / HISTORY_PS));
            if (historyPage > htotalPages) historyPage = htotalPages;
            if (historyPage < 1) historyPage = 1;
            const hstart = (historyPage - 1) * HISTORY_PS;
            const hpageItems = hfiltered.slice(hstart, hstart + HISTORY_PS);
            if (htotal === 0) {{
                historyList.innerHTML = '<p class="search-no-results" style="color:#666;text-align:center;padding:20px;">无匹配结果</p>';
                updateHistoryPager(0, 1);
                return;
            }}
            let html = '';
            hpageItems.forEach((item, i) => {{
                const idx = hstart + i + 1;
                const date = new Date(item.readTime);
                const dateStr = date.toLocaleDateString() + ' ' + date.toLocaleTimeString();

                html += '<div class="book-item" onclick="openHistoryBook(\\'' + item.bookId + '\\', \\'' + item.type + '\\')">' +
                    '<span class="idx">' + idx + '</span>' +
                    '<div class="book-cover">' + (item.type === 'imported' ? '导入' : '文件') + '</div>' +
                    '<div class="book-info">' +
                        '<div class="book-title">' + (item.title || '') + '</div>' +
                        '<div class="book-meta">' + dateStr + ' · 进度 ' + Math.round(item.progress || 0) + '%</div>' +
                    '</div>' +
                    '<div class="book-actions">' +
                        '<button onclick="event.stopPropagation(); removeHistoryItem(\\'' + item.id + '\\')">删除</button>' +
                    '</div>' +
                '</div>';
            }});

            historyList.innerHTML = html;
            historyList.scrollTop = 0;
            updateHistoryPager(htotal, htotalPages);
        }}
        
        let importedPage = 1;
        const IMPORTED_PS = 30;
        function updateImportedPager(total, totalPages) {{
            const info = document.getElementById('importedPageInfo');
            if (info) info.textContent = '第 ' + importedPage + ' 页 / 共 ' + totalPages + ' 页 · ' + total + ' 条';
        }}
        function importedPrev() {{ if (importedPage > 1) {{ importedPage--; loadImportedBooks(); }} }}
        function importedNext() {{ importedPage++; loadImportedBooks(); }}

        async function loadImportedBooks() {{
            const bookList = document.getElementById('importedBookList');
            if (!bookList) return;

            // 检查是否有正在导入的书籍
            const isImporting = IndexedDBUtils.isProcessing || IndexedDBUtils.saveQueue.length > 0;

            // 检查 importedBooks 中是否有正在导入的书籍（isLoaded === undefined）
            const hasLoadingBooks = importedBooks.some(book => book.isLoaded === undefined);

            if (importedBooks.length === 0) {{
                // 没有任何书籍记录，检查 IndexedDB 中是否有数据
                let idbBookCount = 0;
                try {{
                    const bookIds = await IndexedDBUtils.getAllBookIds();
                    idbBookCount = bookIds.length;
                }} catch (e) {{
                    console.error('获取 IndexedDB 信息失败:', e);
                }}

                if (idbBookCount > 0 || isImporting) {{
                    // IndexedDB 中有数据或正在导入
                    bookList.innerHTML = '<div class="empty-state" style="text-align: center; padding: 40px 20px;">' +
                        '<div style="font-size: 48px; margin-bottom: 20px;">⏳</div>' +
                        '<p style="color: #666; font-size: 16px;">正在导入书籍,请稍后</p>' +
                        '</div>';
                }} else {{
                    // 完全没有任何书籍数据
                    bookList.innerHTML = '<div class="empty-state" style="text-align: center; padding: 40px 20px;">' +
                        '<div style="font-size: 48px; margin-bottom: 20px;">📚</div>' +
                        '<p style="color: #666; font-size: 16px;">请添加书籍或目录</p>' +
                        '</div>';
                        }}
                        updateImportedPager(0, 1);
                        return;
            }}

            // 如果有正在导入的书籍或队列中有数据，立即显示导入提示，然后后台检查状态
            if (hasLoadingBooks || isImporting) {{
                bookList.innerHTML = '<div class="empty-state" style="text-align: center; padding: 40px 20px;">' +
                    '<div style="font-size: 48px; margin-bottom: 20px;">⏳</div>' +
                    '<p style="color: #666; font-size: 16px;">正在导入书籍,请稍后</p>' +
                    '<p style="color: #999; font-size: 12px; margin-top: 10px;">已找到 ' + importedBooks.length + ' 本书籍，正在加载内容...</p>' +
                    '</div>';

                // 后台检查书籍状态，完成后自动刷新
                for (const book of importedBooks) {{
                    if (book.isLoaded === undefined) {{
                        try {{
                            const content = await IndexedDBUtils.getBookContent(book.id);
                            book.isLoaded = content !== null;
                        }} catch (error) {{
                            console.warn('检查书籍状态失败:', book.id, error);
                            book.isLoaded = false;
                        }}
                    }}
                }}

                // 所有检查完成后，重新加载显示
                const _p = document.getElementById('importedPageInfo');
                if (_p) _p.textContent = '导入中…';
                loadImportedBooks();
                return;
            }}

            // 所有书籍都加载完成：应用搜索过滤 + 分页（每页 IMPORTED_PS 条）
            const _sInput = document.getElementById('importedSearchInput');
            const term = ((_sInput && _sInput.value) || '').toLowerCase().trim();
            const filtered = term
                ? importedBooks.filter(b => (b.title || '').toLowerCase().includes(term) || (b.fileName || '').toLowerCase().includes(term) || (b.categories || '').toLowerCase().includes(term))
                : importedBooks;
            const total = filtered.length;
            const totalPages = Math.max(1, Math.ceil(total / IMPORTED_PS));
            if (importedPage > totalPages) importedPage = totalPages;
            if (importedPage < 1) importedPage = 1;
            const start = (importedPage - 1) * IMPORTED_PS;
            const pageItems = filtered.slice(start, start + IMPORTED_PS);
            if (total === 0) {{
                bookList.innerHTML = '<p class="search-no-results" style="color:#666;text-align:center;padding:20px;">无匹配结果</p>';
                bookList.scrollTop = 0;
                updateImportedPager(0, 1);
                return;
            }}
            let html = '';
            pageItems.forEach((book, i) => {{
                const idx = start + i + 1;
                const date = new Date(book.importTime);
                const dateStr = date.toLocaleDateString();
                const statusIcon = book.isLoaded === false ? '❌' : '✅';
                const catsFull = String(book.categories || '').split(',').map(function(x){{return x.trim();}}).filter(Boolean).join(' | ');
                const catMeta = catsFull ? ' · <span title="' + escapeHtml(catsFull) + '">分类:' + escapeHtml(trunc(catsFull, 24)) + '</span>' : '';

                html += '<div class="book-item" onclick="openImportedBook(\\'' + book.id + '\\')">' +
                    '<span class="idx">' + idx + '</span>' +
                    '<div class="book-cover">' + statusIcon + '</div>' +
                    '<div class="book-info">' +
                        '<div class="book-title">' + (book.title || '') + '</div>' +
                        '<div class="book-meta">' + dateStr + ' · ' + book.fileName + catMeta + '</div>' +
                    '</div>' +
                    '<div class="book-actions">' +
                        '<button onclick="event.stopPropagation(); copyBookName(\\'' + book.title + '\\')" title="复制书名">复制书名</button>' +
                        (book.filePath ? '<button onclick="event.stopPropagation(); openBookLocation(\\'' + book.filePath + '\\')" title="打开位置">打开位置</button>' : '') +
                        '<button onclick="event.stopPropagation(); deleteImportedBook(\\'' + book.id + '\\')" title="删除书籍">删除</button>' +
                    '</div>' +
                    '</div>';
            }});

            bookList.innerHTML = html;
            bookList.scrollTop = 0;
            updateImportedPager(total, totalPages);
        }}
        
        function loadBookLibrary() {{
            loadReadingHistory();
            loadImportedBooks();

            // 设置定时刷新，当有正在导入的书籍时自动刷新
            if (!window.importRefreshInterval) {{
                window.importRefreshInterval = setInterval(async () => {{
                    // 检查是否有正在导入的书籍（队列中有数据或正在处理）
                    const queueLength = IndexedDBUtils.getQueueLength();
                    const isProcessing = IndexedDBUtils.isProcessing;

                    // 如果有正在导入的书籍，刷新显示
                    if (queueLength > 0 || isProcessing) {{
                        console.log('自动刷新导入状态...');
                        await loadImportedBooks();
                    }}
                }}, 2000); // 每2秒检查一次
            }}
        }}

        // 停止定时刷新
        function stopImportRefresh() {{
            if (window.importRefreshInterval) {{
                clearInterval(window.importRefreshInterval);
                window.importRefreshInterval = null;
            }}
        }}
        
        // 初始化书籍状态检查
        async function initBookStatusCheck() {{
            console.log('开始检查书籍状态...');
            let needsUpdate = false;
            
            for (const book of importedBooks) {{
                if (book.isLoaded === undefined) {{
                    // 检查 IndexedDB 中是否有内容
                    try {{
                        const content = await IndexedDBUtils.getBookContent(book.id);
                        book.isLoaded = content !== null;
                        needsUpdate = true;
                        console.log(`书籍 ${{book.title}} 状态更新为:`, book.isLoaded ? '已加载' : '未加载');
                    }} catch (error) {{
                        console.warn('检查书籍状态失败:', book.id, error);
                        book.isLoaded = false;
                        needsUpdate = true;
                    }}
                }}
            }}
            
            if (needsUpdate) {{
                await saveImportedBooksToStorage();
                // 刷新书籍列表显示
                const bookList = document.getElementById('importedBookList');
                if (bookList && bookList.children.length > 0) {{
                    loadImportedBooks();
                }}
            }}
        }}
        
        function openHistoryBook(bookId, type) {{
            if (type === 'imported') {{
                openImportedBook(bookId);
            }} else {{
                showNotification('文件类型暂不支持重新打开');
            }}
        }}
        
        async function openImportedBook(bookId) {{
            const book = importedBooks.find(b => b.id === bookId);
            if (!book) {{
                showNotification('书籍不存在');
                return;
            }}
            
            // 更新当前书籍ID并重新加载进度
            updateCurrentBook(bookId);

            // 关键修复：切换到本书后，必须按当前 BOOK_ID 重新加载该书的笔记/高亮。
            // 否则 notes/highlights 仍是页面初始化时按初始 BOOK_ID 加载的数组，
            // 刷新页面或切换书籍后，reapplyAllNoteAnchors 会用错误的（空）数组重绘，导致图标丢失。
            notes = loadBookArr('reader_notes');
            highlights = loadBookArr('reader_highlights');
            if (typeof updateNotesList === 'function') updateNotesList();
            if (typeof updateHighlightsList === 'function') updateHighlightsList();

            // 更新内容
            const contentEl = document.getElementById('content');
            if (contentEl) {{
                // 首先尝试直接从 IndexedDB 获取内容
                try {{
                    const content = await IndexedDBUtils.getBookContent(bookId);
                    if (content) {{
                        // 内容存在，直接显示
                        contentEl.innerHTML = content;
                        if (typeof reapplyAllNoteAnchors === 'function') reapplyAllNoteAnchors();
                        if (typeof reapplyAllHighlights === 'function') reapplyAllHighlights();
                        // 更新书籍状态为已加载
                        if (book.isLoaded === undefined) {{
                            book.isLoaded = true;
                            await saveImportedBooksToStorage();
                        }}
                    }} else {{
                        // 内容不存在，可能是还在加载中
                        if (book.isLoaded === undefined) {{
                            // 显示加载状态并开始轮询
                            contentEl.innerHTML = '<div style="text-align: center; padding: 50px 20px;">' +
                                                 '<div style="font-size: 48px; margin-bottom: 20px;">⏳</div>' +
                                                 '<h2>' + book.title + '</h2>' +
                                                 '<p style="color: #666; margin: 20px 0;">正在加载书籍内容...</p>' +
                                                 '<p style="color: #666;">请稍候，正在处理大量书籍</p>' +
                                                 '<div id="loadingProgress" style="margin-top: 20px;">' +
                                                 '<div style="width: 200px; height: 4px; background: #eee; border-radius: 2px; margin: 0 auto;">' +
                                                 '<div id="progressBar" style="width: 0%; height: 100%; background: #4CAF50; border-radius: 2px; transition: width 0.3s;"></div>' +
                                                 '</div>' +
                                                 '</div>' +
                                                 '</div>';
                            
                            // 开始轮询检查内容是否加载完成
                            let attempts = 0;
                            const maxAttempts = 60; // 最多检查60次（约30秒）
                            const checkInterval = setInterval(async () => {{
                                attempts++;
                                
                                // 更新进度条
                                const progressBar = document.getElementById('progressBar');
                                if (progressBar) {{
                                    const progress = Math.min((attempts / maxAttempts) * 100, 90);
                                    progressBar.style.width = progress + '%';
                                }}
                                
                                try {{
                                    const updatedContent = await IndexedDBUtils.getBookContent(bookId);
                                    if (updatedContent) {{
                                        clearInterval(checkInterval);
                                        contentEl.innerHTML = updatedContent;
                                        if (typeof reapplyAllNoteAnchors === 'function') reapplyAllNoteAnchors();
                                        if (typeof reapplyAllHighlights === 'function') reapplyAllHighlights();
                                        book.isLoaded = true;
                                        await saveImportedBooksToStorage();
                                        showNotification('书籍加载完成：' + book.title);
                                    }} else if (attempts >= maxAttempts) {{
                                        // 超时
                                        clearInterval(checkInterval);
                                        contentEl.innerHTML = '<div style="text-align: center; padding: 50px 20px;">' +
                                                             '<div style="font-size: 48px; margin-bottom: 20px;">⏱️</div>' +
                                                             '<h2>' + book.title + '</h2>' +
                                                             '<p style="color: #ff666;">加载超时</p>' +
                                                             '<p style="color: #666;">书籍可能仍在处理中，请稍后再试</p>' +
                                                             '</div>';
                                    }}
                                }} catch (error) {{
                                    console.error('检查书籍状态失败:', error);
                                }}
                            }}, 500); // 每500ms检查一次
                        }} else {{
                            // 内容确实不存在
                            contentEl.innerHTML = '<div style="text-align: center; padding: 50px 20px;">' +
                                                 '<div style="font-size: 48px; margin-bottom: 20px;">📖</div>' +
                                                 '<h2>' + book.title + '</h2>' +
                                                 '<p style="color: #666; margin: 20px 0;">书籍内容未找到</p>' +
                                                 '<p style="color: #666;">请重新导入此文件</p>' +
                                                 '</div>';
                        }}
                    }}
                }} catch (error) {{
                    console.error('从 IndexedDB 读取内容失败:', error);
                    // IndexedDB 读取失败，显示错误但不设置超时
                    contentEl.innerHTML = '<div style="text-align: center; padding: 50px 20px;">' +
                                         '<div style="font-size: 48px; margin-bottom: 20px;">⚠️</div>' +
                                         '<h2>' + book.title + '</h2>' +
                                         '<p style="color: #ff666;">读取书籍失败</p>' +
                                         '<p style="color: #666;">请尝试重新导入此文件</p>' +
                                         '</div>';
                }}
            }}
            
            // 更新页面标题
            document.title = book.title + ' - 浏览器阅读器';
            
            // 更新阅读历史
            addToReadingHistory(book.title, 'imported', bookId);
            
            // 更新最后阅读时间
            book.lastReadTime = Date.now();
            await saveImportedBooksToStorage();
            
            // 关闭书库面板
            toggleBookLibrary();
            
            // 延迟加载进度，等待内容完全渲染
            setTimeout(() => {{
                loadBookProgress();
            }}, 100);
            
            showNotification('已打开书籍：' + book.title);
        }}
        
        function removeHistoryItem(itemId) {{
            if (!confirm('确定要删除这条历史记录吗？')) {{
                return;
            }}
            
            readingHistory = readingHistory.filter(item => item.id !== itemId);
            localStorage.setItem('readingHistory', JSON.stringify(readingHistory));
            loadReadingHistory();
            showNotification('历史记录已删除');
        }}
        
        // 复制书名
        function copyBookName(bookTitle) {{
            try {{
                navigator.clipboard.writeText(bookTitle).then(() => {{
                    showNotification('书名已复制: ' + bookTitle);
                }}).catch(err => {{
                    // 如果 clipboard API 失败，使用传统方法
                    const textarea = document.createElement('textarea');
                    textarea.value = bookTitle;
                    textarea.style.position = 'fixed';
                    textarea.style.opacity = '0';
                    document.body.appendChild(textarea);
                    textarea.select();
                    try {{
                        document.execCommand('copy');
                        showNotification('书名已复制: ' + bookTitle);
                    }} catch (e) {{
                        showNotification('复制失败，请手动复制');
                    }}
                    document.body.removeChild(textarea);
                }});
            }} catch (error) {{
                console.error('复制书名失败:', error);
                showNotification('复制失败: ' + error.message);
            }}
        }}

        // 打开书籍位置
        function openBookLocation(filePath) {{
            if (!filePath) {{
                showNotification('此书籍没有路径信息（可能是单独导入的书籍）');
                return;
            }}

            // 显示书籍路径信息
            // 注意：浏览器环境无法直接打开本地文件夹，这里只显示路径
            const pathParts = filePath.split('/');
            const fileName = pathParts[pathParts.length - 1];
            const directory = pathParts.slice(0, -1).join('/') || '/';

            // 复制路径到剪贴板
            navigator.clipboard.writeText(filePath).then(() => {{
                showNotification('书籍路径已复制到剪贴板：\\n' + filePath + '\\n\\n请在文件管理器中手动打开该目录');
            }}).catch(() => {{
                // 如果复制失败，直接显示通知
                showNotification('书籍位置：' + filePath + '\\n（请手动在文件管理器中打开）');
            }});
        }}

        async function deleteImportedBook(bookId) {{
            if (!confirm('确定要删除这本书吗？删除后无法恢复。')) {{
                return;
            }}
            
            importedBooks = importedBooks.filter(book => book.id !== bookId);
            await saveImportedBooksToStorage();
            
            // 从 IndexedDB 中删除书籍内容
            try {{
                await IndexedDBUtils.deleteBookContent(bookId);
            }} catch (error) {{
                console.error('从 IndexedDB 删除书籍内容失败:', error);
            }}
            
            // 同时删除相关的历史记录
            readingHistory = readingHistory.filter(item => item.bookId !== bookId);
            localStorage.setItem('readingHistory', JSON.stringify(readingHistory));
            
            loadImportedBooks();
            showNotification('书籍已删除');
        }}
        
        function clearHistory() {{
            if (!confirm('确定要清空所有阅读历史吗？')) {{
                return;
            }}
            
            readingHistory = [];
            localStorage.setItem('readingHistory', JSON.stringify(readingHistory));
            loadReadingHistory();
            showNotification('阅读历史已清空');
        }}
        
        async function clearAllImportedBooks() {{
            const bookCount = importedBooks.length;
            if (bookCount === 0) {{
                showNotification('没有需要清空的书籍');
                return;
            }}
            
            if (!confirm('确定要清空所有 ' + bookCount + ' 本导入书籍吗？此操作将删除所有书籍内容和阅读进度，且无法恢复！')) {{
                return;
            }}
            
            // 二次确认
            if (!confirm('此操作不可逆！确定要继续吗？')) {{
                return;
            }}
            
            try {{
                // 从 IndexedDB 中删除所有书籍内容
                for (const book of importedBooks) {{
                    try {{
                        await IndexedDBUtils.deleteBookContent(book.id);
                    }} catch (error) {{
                        console.error('删除 IndexedDB 内容失败:', book.id, error);
                    }}
                }}
                
                // 清空导入书籍列表
                importedBooks = [];
                await saveImportedBooksToStorage();
                
                // 清空所有相关的阅读历史
                readingHistory = readingHistory.filter(item => item.type !== 'imported');
                localStorage.setItem('readingHistory', JSON.stringify(readingHistory));
                
                // 清空所有书籍的阅读进度
                const allKeys = Object.keys(localStorage);
                allKeys.forEach(key => {{
                    if (key.startsWith('localReadingProgress_imported_')) {{
                        localStorage.removeItem(key);
                    }}
                }});
                
                // 刷新显示
                loadImportedBooks();
                loadReadingHistory();
                
                showNotification('已清空所有 ' + bookCount + ' 本导入书籍');
                
            }} catch (error) {{
                console.error('清空所有书籍失败:', error);
                showNotification('清空书籍失败: ' + error.message);
            }}
        }}
        
        function refreshHistory() {{
            loadReadingHistory();
            showNotification('历史记录已刷新');
        }}
        
        function exportLibrary() {{
            const libraryData = {{
                importedBooks: importedBooks,
                readingHistory: readingHistory,
                exportTime: Date.now()
            }};
            
            const dataStr = JSON.stringify(libraryData, null, 2);
            const dataBlob = new Blob([dataStr], {{type: 'application/json'}});
            const url = URL.createObjectURL(dataBlob);
            
            const link = document.createElement('a');
            link.href = url;
            link.download = 'book_library_' + new Date().toISOString().split('T')[0] + '.json';
            link.click();
            
            URL.revokeObjectURL(url);
            showNotification('书库已导出');
        }}
        
        // 显示添加目录弹窗
        function showAddDirectoryModal() {{
            const modal = document.getElementById('addDirectoryModal');
            const directoryDropZone = document.getElementById('directoryDropZone');
            const directoryInput = document.getElementById('directoryInput');
            
            if (modal) {{
                modal.style.display = 'block';
            }}
            
            // 设置目录选择区域的点击事件
            if (directoryDropZone && directoryInput) {{
                directoryDropZone.onclick = function() {{
                    directoryInput.click();
                }};
            }}

            // 关闭书库面板
            toggleBookLibrary();
        }}
        
        // 处理目录选择
        function handleDirectorySelect(event) {{
            const files = event.target.files;
            
            if (files && files.length > 0) {{
                // 保存文件列表到全局变量
                selectedDirectoryFiles = Array.from(files);
                
                // 获取第一个文件的路径（所有文件都在同一目录）
                const firstFile = files[0];
                const directoryPath = firstFile.webkitRelativePath.split('/')[0];
                
                const directoryPathInput = document.getElementById('directoryPath');
                if (directoryPathInput) {{
                    directoryPathInput.value = directoryPath;
                }}
                
                showNotification('已选择目录: ' + directoryPath + '，共 ' + files.length + ' 个文件');
            }} else {{
                showNotification('未选择目录');
                selectedDirectoryFiles = null;
            }}
        }}
        
        // 关闭添加目录弹窗
        function closeAddDirectoryModal() {{
            const modal = document.getElementById('addDirectoryModal');
            const directoryPathInput = document.getElementById('directoryPath');
            
            if (modal) {{
                modal.style.display = 'none';
            }}
            
            // 清空目录路径和文件列表
            if (directoryPathInput) {{
                directoryPathInput.value = '';
            }}
            selectedDirectoryFiles = null;
        }}
        
        // 确认添加目录
        async function confirmAddDirectory() {{
            const directoryPathInput = document.getElementById('directoryPath');
            
            if (!directoryPathInput) {{
                showNotification('无法获取输入框');
                return;
            }}
            
            const directoryPath = directoryPathInput.value.trim();
            
            // 检查是否已选择目录文件
            if (!selectedDirectoryFiles || selectedDirectoryFiles.length === 0) {{
                showNotification('请选择目录');
                return;
            }}
            
            // 支持的书籍文件扩展名
            const supportedExtensions = ['.txt', '.html', '.htm', '.md', '.pdf', '.epub', '.mobi', '.azw', '.azw3'];
            
            // 创建右下角悬浮指示器
            const floatingIndicator = document.createElement('div');
            floatingIndicator.id = 'importFloatingIndicator';
            floatingIndicator.style.cssText = `
                position: fixed;
                bottom: 20px;
                right: 20px;
                background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
                color: white;
                padding: 12px 20px;
                border-radius: 50px;
                box-shadow: 0 4px 15px rgba(0,0,0,0.3);
                cursor: pointer;
                z-index: 9999;
                font-size: 14px;
                font-weight: 500;
                display: none;
                align-items: center;
                gap: 10px;
                transition: all 0.3s ease;
                user-select: none;
            `;
            floatingIndicator.innerHTML = `
                <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                    <circle cx="12" cy="12" r="10"></circle>
                    <path d="M12 6v6l4 2"></path>
                </svg>
                <span>正在导入 <strong id="indicatorCount">0</strong> / <strong id="indicatorTotal">0</strong></span>
            `;
            document.body.appendChild(floatingIndicator);

            // 悬浮指示器悬停效果
            floatingIndicator.onmouseenter = function() {{
                this.style.transform = 'scale(1.05)';
                this.style.boxShadow = '0 6px 20px rgba(0,0,0,0.4)';
            }};
            floatingIndicator.onmouseleave = function() {{
                this.style.transform = 'scale(1)';
                this.style.boxShadow = '0 4px 15px rgba(0,0,0,0.3)';
            }};

            // 点击悬浮指示器打开进度窗口
            floatingIndicator.onclick = function() {{
                if (progressModal) {{
                    // 恢复到完整进度窗口
                    progressModal.style.position = 'fixed';
                    progressModal.style.top = '50%';
                    progressModal.style.left = '50%';
                    progressModal.style.transform = 'translate(-50%, -50%)';
                    progressModal.style.width = '300px';
                    progressModal.style.bottom = 'auto';
                    progressModal.style.right = 'auto';

                    // 恢复按钮
                    const btnContainer = progressModal.querySelector('div[style*="margin-top: 15px"]');
                    if (btnContainer) {{
                        btnContainer.innerHTML = `
                            <button id="bgImportBtn" style="padding: 5px 15px; background: #2196F3; color: white; border: none; border-radius: 4px; cursor: pointer;">后台导入</button>
                            <button id="viewLibraryBtn" style="padding: 5px 15px; background: #4CAF50; color: white; border: none; border-radius: 4px; cursor: pointer;">查看书库</button>
                            <button id="cancelAddBtn" style="padding: 5px 15px; background: #f44336; color: white; border: none; border-radius: 4px; cursor: pointer;">取消</button>
                        `;

                        // 重新绑定按钮事件
                        document.getElementById('bgImportBtn').onclick = function() {{
                            convertToMiniModal();
                        }};
                        document.getElementById('viewLibraryBtn').onclick = async function() {{
                            await saveImportedBooksToStorage();
                            loadImportedBooks();
                            toggleBookLibrary();
                            showNotification(`已刷新书库，已导入 ${{addedCount}} 本书籍`);
                        }};
                        document.getElementById('cancelAddBtn').onclick = function() {{
                            progressModal.style.display = 'none';
                            floatingIndicator.style.display = 'flex';
                            showNotification('导入在后台继续进行，点击右下角指示器查看进度');
                        }};
                    }}

                    // 恢复标题
                    const titleEl = progressModal.querySelector('h3');
                    if (titleEl) {{
                        titleEl.textContent = '正在添加书籍...';
                    }}

                    progressModal.style.display = 'block';
                    floatingIndicator.style.display = 'none';
                }}
            }};

            // 转换为迷你进度窗口
            function convertToMiniModal() {{
                if (progressModal) {{
                    progressModal.style.position = 'fixed';
                    progressModal.style.bottom = '20px';
                    progressModal.style.right = '20px';
                    progressModal.style.top = 'auto';
                    progressModal.style.left = 'auto';
                    progressModal.style.width = '300px';
                    progressModal.style.zIndex = '10000';
                    progressModal.style.minHeight = 'auto';

                    // 隐藏取消和查看书库按钮，只保留关闭按钮
                    const btnContainer = progressModal.querySelector('div[style*="margin-top: 15px"]');
                    if (btnContainer) {{
                        btnContainer.innerHTML = '<button id="closeBgImportBtn" style="padding: 5px 15px; background: #999; color: white; border: none; border-radius: 4px; cursor: pointer;">关闭</button>';
                        document.getElementById('closeBgImportBtn').onclick = function() {{
                            progressModal.style.display = 'none';
                            floatingIndicator.style.display = 'flex';
                            showNotification('导入在后台继续进行，点击右下角指示器查看进度');
                        }};
                    }}

                    // 简化进度显示
                    const titleEl = progressModal.querySelector('h3');
                    if (titleEl) {{
                        titleEl.textContent = '后台导入中...';
                    }}
                }}
            }}

            // 显示进度提示
                const progressModal = document.createElement('div');
                progressModal.style.cssText = `
                    position: fixed;
                    top: 50%;
                    left: 50%;
                    transform: translate(-50%, -50%);
                    background: white;
                    padding: 30px;
                    border-radius: 8px;
                    box-shadow: 0 4px 20px rgba(0,0,0,0.3);
                    z-index: 10000;
                    text-align: center;
                    min-width: 300px;
                `;
                progressModal.innerHTML = `
                    <h3 style="margin: 0 0 15px 0;">正在添加书籍...</h3>
                    <div style="margin-bottom: 10px;">
                        <span id="progressText">准备处理文件...</span>
                    </div>
                    <div style="width: 100%; height: 8px; background: #f0f0f0; border-radius: 4px; overflow: hidden;">
                        <div id="progressBar" style="width: 0%; height: 100%; background: #4CAF50; transition: width 0.3s;"></div>
                    </div>
                    <div style="margin-top: 10px; font-size: 12px; color: #666;">
                        <span id="progressCount">0 / 0</span>
                    </div>
                    <div style="margin-top: 15px; display: flex; gap: 10px; justify-content: center;">
                        <button id="bgImportBtn" style="padding: 5px 15px; background: #2196F3; color: white; border: none; border-radius: 4px; cursor: pointer;">后台导入</button>
                        <button id="viewLibraryBtn" style="padding: 5px 15px; background: #4CAF50; color: white; border: none; border-radius: 4px; cursor: pointer;">查看书库</button>
                        <button id="cancelAddBtn" style="padding: 5px 15px; background: #f44336; color: white; border: none; border-radius: 4px; cursor: pointer;">取消</button>
                    </div>
                `;
                document.body.appendChild(progressModal);

                // 添加取消按钮事件
                const cancelBtn = document.getElementById('cancelAddBtn');
                if (cancelBtn) {{
                    cancelBtn.onclick = function() {{
                        if (progressModal && progressModal.parentElement) {{
                            progressModal.remove();
                        }}
                        // 显示悬浮指示器
                        floatingIndicator.style.display = 'flex';
                        // 设置指示器总数
                        const indicatorTotal = document.getElementById('indicatorTotal');
                        if (indicatorTotal) {{
                            indicatorTotal.textContent = bookFiles.length;
                        }}
                        showNotification('导入在后台继续进行，点击右下角指示器查看进度');
                    }};
                }}
                
            // 先过滤出支持的书籍文件（在try外部定义，确保在catch中也能访问）
            const bookFiles = selectedDirectoryFiles.filter(file => {{
                const fileName = file.name.toLowerCase();
                return supportedExtensions.some(ext => fileName.endsWith(ext));
            }});
            
            try {{
                const progressBar = document.getElementById('progressBar');
                const progressText = document.getElementById('progressText');
                const progressCount = document.getElementById('progressCount');
                
                if (bookFiles.length === 0) {{
                    progressModal.remove();
                    showNotification('目录中没有找到支持的书籍文件');
                    return;
                }}
                
                progressCount.textContent = `0 / ${{bookFiles.length}}`;

                // 初始化悬浮指示器
                const indicatorTotal = document.getElementById('indicatorTotal');
                const indicatorCount = document.getElementById('indicatorCount');
                if (indicatorTotal) {{
                    indicatorTotal.textContent = bookFiles.length;
                }}
                if (indicatorCount) {{
                    indicatorCount.textContent = '0';
                }}

                // 将扫描到的书籍添加到导入书籍列表
                let addedCount = 0;
                let processedCount = 0;
                let isBackgroundImport = false; // 是否切换到后台导入
                let refreshCounter = 0; // 刷新计数器

                // 添加后台导入按钮事件
                const bgImportBtn = document.getElementById('bgImportBtn');
                const viewLibraryBtn = document.getElementById('viewLibraryBtn');

                if (bgImportBtn) {{
                    bgImportBtn.onclick = function() {{
                        isBackgroundImport = true;
                        convertToMiniModal();
                        showNotification('已切换到后台导入，您可以查看已导入的书籍');
                    }};
                }}

                if (viewLibraryBtn) {{
                    viewLibraryBtn.onclick = async function() {{
                        // 先保存当前进度
                        await saveImportedBooksToStorage();
                        loadImportedBooks();
                        showNotification(`已刷新书库，已导入 ${{addedCount}} 本书籍`);
                    }};
                }}

                // 使用队列逐个处理书籍文件，避免 Safari 并发压力过大
                const processFileQueue = async function(files) {{
                    // 在开始导入前立即刷新书库，显示"正在导入"状态
                    await loadImportedBooks();

                    for (let i = 0; i < files.length; i++) {{
                        const file = files[i];
                        processedCount++;

                        // 更新进度
                        if (progressBar) {{
                            const progress = (processedCount / files.length) * 100;
                            progressBar.style.width = progress + '%';
                        }}
                        if (progressText) {{
                            progressText.textContent = `正在处理: ${{file.name}}`;
                        }}
                        if (progressCount) {{
                            progressCount.textContent = `${{processedCount}} / ${{files.length}}`;
                        }}

                        // 更新悬浮指示器
                        if (indicatorCount) {{
                            indicatorCount.textContent = processedCount;
                        }}

                        // 检查是否已存在
                        const exists = importedBooks.find(b => b.fileName === file.name);
                        if (!exists) {{
                            // 检查文件类型
                            const fileName = file.name.toLowerCase();
                            let content = '';

                            if (fileName.endsWith('.txt') || fileName.endsWith('.md')) {{
                                // 对于文本文件，读取内容
                                const bookId = 'imported_' + Date.now() + '_' + Math.random().toString(36).substr(2, 9);

                                // 先添加元数据到列表，标记为正在加载
                                importedBooks.push({{
                                    id: bookId,
                                    title: file.name.replace(/\.[^/.]+$/, ""),
                                    fileName: file.name,
                                    importTime: Date.now(),
                                    filePath: file.webkitRelativePath,
                                    isLoaded: undefined // 正在加载
                                }});
                                addedCount++;

                                // 读取文件内容并保存到 IndexedDB
                                try {{
                                    const textContent = await new Promise((resolve, reject) => {{
                                        const reader = new FileReader();
                                        reader.onload = (e) => resolve(e.target.result);
                                        reader.onerror = (e) => reject(reader.error);
                                        reader.readAsText(file);
                                    }});

                                    const bookData = importedBooks.find(b => b.fileName === file.name);
                                    if (bookData) {{
                                        bookData.categories = classifyCategoriesLocally(bookData.title, '', textContent);
                                        const formattedContent = '<div style="padding: 20px; line-height: 1.8; white-space: pre-wrap;">' +
                                                              textContent.replace(/</g, '&lt;').replace(/>/g, '&gt;') + '</div>';

                                        // 使用队列保存，避免并发压力
                                        await IndexedDBUtils.addToQueue(bookId, formattedContent);
                                        bookData.isLoaded = true;
                                        console.log('书籍内容已保存到 IndexedDB:', file.name);

                                        // 每处理完 5 本书（或在后台导入模式下每处理完 1 本）就保存并刷新
                                        refreshCounter++;
                                        if (refreshCounter >= (isBackgroundImport ? 1 : 5)) {{
                                            await saveImportedBooksToStorage();
                                            loadImportedBooks();
                                            refreshCounter = 0;
                                            if (isBackgroundImport) {{
                                                console.log('后台导入：已刷新书库，已导入', addedCount, '本书籍');
                                            }}
                                        }}
                                    }}
                                }} catch (error) {{
                                    console.error('处理文件失败:', file.name, error);
                                    const bookData = importedBooks.find(b => b.fileName === file.name);
                                    if (bookData) {{
                                        bookData.isLoaded = false;
                                    }}
                                }}
                            }} else {{
                                // 其他文件类型显示提示，保存到 IndexedDB
                                content = '<div style="text-align: center; padding: 50px 20px;">' +
                                         '<div style="font-size: 48px; margin-bottom: 20px;">📚</div>' +
                                         '<h2>' + file.name + '</h2>' +
                                         '<p style="color: #666; margin: 20px 0;">路径: ' + file.webkitRelativePath + '</p>' +
                                         '<p style="color: #666;">大小: ' + (file.size / 1024 / 1024).toFixed(2) + ' MB</p>' +
                                         '<p style="color: #666;">此文件类型需要后端解析</p>' +
                                         '</div>';

                                const bookId = 'imported_' + Date.now() + '_' + Math.random().toString(36).substr(2, 9);
                                importedBooks.push({{
                                    id: bookId,
                                    title: file.name.replace(/\.[^/.]+$/, ""),
                                    fileName: file.name,
                                    importTime: Date.now(),
                                    filePath: file.webkitRelativePath,
                                    isLoaded: true,
                                    categories: classifyCategoriesLocally(file.name.replace(/\.[^/.]+$/, ""), '', '')
                                }});
                                addedCount++;

                                // 使用队列保存
                                await IndexedDBUtils.addToQueue(bookId, content).catch(err => {{
                                    console.error('保存提示内容失败:', err);
                                }});
                            }}
                        }}

                        // 每处理完一个文件后短暂延迟，让 IndexedDB 有时间处理
                        if (i < files.length - 1) {{
                            await new Promise(resolve => setTimeout(resolve, 150));
                        }}
                    }}
                }};

                // 开始处理文件队列
                await processFileQueue(bookFiles);

                // 保存到本地存储
                await saveImportedBooksToStorage();

                // 刷新列表
                loadImportedBooks();

                // 关闭进度模态框
                if (progressModal && progressModal.parentElement) {{
                    progressModal.remove();
                }}

                // 移除悬浮指示器
                if (floatingIndicator && floatingIndicator.parentElement) {{
                    floatingIndicator.remove();
                }}

                // 关闭弹窗
                closeAddDirectoryModal();

                showNotification(`成功添加 ${{addedCount}} 本书籍（总共处理 ${{bookFiles.length}} 个文件）`);

            }} catch (error) {{
                console.error('添加目录出错:', error);

                // 关闭进度模态框
                if (progressModal && progressModal.parentElement) {{
                    progressModal.remove();
                }}

                // 移除悬浮指示器
                if (floatingIndicator && floatingIndicator.parentElement) {{
                    floatingIndicator.remove();
                }}

                showNotification('添加目录时出错: ' + error.message);
            }}
        }}
        
        // 页面关闭前保存进度和统计
        window.addEventListener('beforeunload', function() {{
            // 保存阅读统计
            const sessionElapsed = Math.floor((Date.now() - sessionStartTime) / 1000);
            const newTotalTime = totalReadingTime + sessionElapsed;
            localStorage.setItem('totalReadingTime', newTotalTime.toString());
            
            const scrollTop = window.scrollY;
            // 使用 document.documentElement.scrollHeight 更准确
            const scrollHeight = document.documentElement.scrollHeight || document.body.scrollHeight;
            const clientHeight = window.innerHeight;

            console.log('beforeunload - scrollTop:', scrollTop, 'scrollHeight:', scrollHeight, 'clientHeight:', clientHeight);
            console.log('beforeunload - 页面加载冷却状态:', isPageLoading, '冷却剩余时间:', Math.max(0, pageLoadCooldown - (Date.now() - pageLoadStartTime)) / 1000, 's');

            let progress;
            // 如果还在页面加载冷却期间且有缓存的进度,使用缓存的值
            const elapsedTime = Date.now() - pageLoadStartTime;
            if (elapsedTime < pageLoadCooldown && cachedProgress !== null) {{
                console.log('beforeunload - 使用缓存的进度值:', cachedProgress);
                progress = cachedProgress * 100; // 转换为百分比
            }} else {{
                // 否则重新计算
                const scrollableHeight = Math.max(scrollHeight - clientHeight, 1);
                progress = (scrollTop / scrollableHeight) * 100;
                progress = Math.min(100, Math.max(0, progress));
                console.log('beforeunload - 重新计算进度:', progress);
            }}

            console.log('beforeunload - 最终使用的进度(百分比):', progress.toFixed(2) + '%');

            // 将百分比(0-100)转换为小数(0-1)保存到数据库
            // 使用高精度(15位小数)以匹配终端阅读器的精度
            const progressDecimal = progress / 100;

            // 计算页数（假设每页1000px）
            const estimatedPageHeight = 1000;
            const total_pages = Math.max(1, Math.floor(scrollHeight / estimatedPageHeight));
            const current_page = Math.min(total_pages, Math.floor(progressDecimal * total_pages));

            // 计算字数（估算）
            const content = document.getElementById('content');
            let word_count = 0;
            if (content) {{
                word_count = content.textContent.replace(/\\s+/g, '').length;
            }}

            const data = {{
                book_id: PROGRESS_BOOK_KEY,
                progress: progressDecimal.toFixed(15),
                scrollTop: scrollTop,
                scrollHeight: scrollHeight,
                current_page: current_page,
                total_pages: total_pages,
                word_count: word_count,
                timestamp: Date.now(),
                reading_time: newTotalTime
            }};

            // 总是保存到本地localStorage作为备份（始终保存，不管是否启用同步）
            try {{
                setLocalProgressData(data);
                console.log('beforeunload - 进度已保存到本地存储 [书籍ID:', BOOK_ID + ']');
            }} catch (e) {{
                console.log('beforeunload - 保存进度到本地存储失败:', e);
            }}

            // 如果有SAVE_PROGRESS_URL且启用进度同步，也发送到服务器
            if (SAVE_PROGRESS_URL && progressSyncEnabled) {{
                console.log('beforeunload - 发送数据(小数):', data);
                console.log('beforeunload - 发送JSON:', JSON.stringify(data));
                // 注意：sendBeacon 无法设置自定义请求头(如 X-Book-ID / X-API-Key)，
                // 因此必须把 book_id 与密钥都通过 URL 查询参数传递（服务端同时支持
                // 请求头与 ?key= 查询两种校验方式）。
                try {{
                    const sep = SAVE_PROGRESS_URL.indexOf('?') >= 0 ? '&' : '?';
                    const beaconUrl = SAVE_PROGRESS_URL + sep + 'key=' + encodeURIComponent(READER_SECRET || '');
                    const blob = new Blob([JSON.stringify(data)], {{ type: 'application/json' }});
                    navigator.sendBeacon(beaconUrl, blob);
                }} catch (e) {{
                    navigator.sendBeacon(SAVE_PROGRESS_URL, JSON.stringify(data));
                }}
            }} else {{
                if (!SAVE_PROGRESS_URL) {{
                    console.log('beforeunload - SAVE_PROGRESS_URL 为空，仅保存到本地');
                    console.log('beforeunload - SAVE_PROGRESS_URL类型:', typeof SAVE_PROGRESS_URL);
                    console.log('beforeunload - SAVE_PROGRESS_URL值:', SAVE_PROGRESS_URL);
                }} else if (!progressSyncEnabled) {{
                    console.log('beforeunload - 进度同步已禁用，仅保存到本地');
                    console.log('beforeunload - 但SAVE_PROGRESS_URL存在:', SAVE_PROGRESS_URL);
                }}
            }}
        }});

        // 显示存储使用情况
        async function showStorageInfo() {{
            try {{
                let totalSize = 0;
                let itemCount = 0;
                
                for (let key in localStorage) {{
                    if (localStorage.hasOwnProperty(key)) {{
                        totalSize += localStorage[key].length;
                        itemCount++;
                    }}
                }}
                
                const usedMB = (totalSize / 1024 / 1024).toFixed(2);
                const quotaMB = 5;
                const usagePercent = ((usedMB / quotaMB) * 100).toFixed(1);
                
                let status = usagePercent > 80 ? '存储空间不足' : '正常';
                
                // 获取 IndexedDB 中的书籍数量
                let idbBookCount = 0;
                try {{
                    const bookIds = await IndexedDBUtils.getAllBookIds();
                    idbBookCount = bookIds.length;
                }} catch (e) {{
                    console.error('获取 IndexedDB 信息失败:', e);
                }}
                
                const message = 'LocalStorage使用: ' + usedMB + 'MB / ' + quotaMB + 'MB (' + usagePercent + '%)\\n' +
                               'IndexedDB书籍数: ' + idbBookCount + ' 本\\n' +
                               '状态: ' + status;
                
                showNotification(message, 5000);
                
                if (usagePercent > 80) {{
                    setTimeout(async () => {{
                        if (confirm('存储空间即将用尽，是否清理旧书籍？')) {{
                            importedBooks.sort((a, b) => a.importTime - b.importTime);
                            const removeCount = Math.floor(importedBooks.length / 2);
                            
                            // 同时从 IndexedDB 中删除
                            for (let i = 0; i < removeCount; i++) {{
                                if (importedBooks[i]) {{
                                    IndexedDBUtils.deleteBookContent(importedBooks[i].id).catch(e => {{
                                        console.error('删除 IndexedDB 内容失败:', e);
                                    }});
                                }}
                            }}
                            
                            importedBooks.splice(0, removeCount);
                            await saveImportedBooksToStorage();
                            loadImportedBooks();
                            showNotification('已清理 ' + removeCount + ' 本旧书籍');
                        }}
                    }}, 1000);
                }}
                
            }} catch (error) {{
                showNotification('获取存储信息失败: ' + error.message);
            }}
        }}
    </script>

    <!-- 查看文件信息弹窗 -->
    <div class="file-view-modal" id="fileViewModal" style="display: none;">
        <h3 id="fileViewTitle"><script>document.write(t('browser_reader.view_file_title'));</script></h3>
        <div class="file-info-row"><span><script>document.write(t('browser_reader.view_file_name'));</script></span><span id="fileViewName"></span></div>
        <div class="file-info-row"><span><script>document.write(t('common.path'));</script></span><span id="fileViewPath"></span></div>
        <div class="file-info-row"><span><script>document.write(t('common.size'));</script></span><span id="fileViewSize"></span></div>
        <div class="file-info-row"><span><script>document.write(t('common.format'));</script></span><span id="fileViewFormat"></span></div>
        <div class="file-actions">
            <button onclick="downloadCurrentFile()"><script>document.write(t('browser_reader.view_file_download'));</script></button>
            <button onclick="closeFileView()"><script>document.write(t('common.close'));</script></button>
        </div>
    </div>

    <!-- 生词本面板 -->
    <div class="vocab-panel" id="vocabPanel">
        <div class="vocab-header">
            <h3 id="vocabTitle"><script>document.write(t('common.vocab'));</script></h3>
            <button class="vocab-close" onclick="toggleVocabPanel()">×</button>
        </div>
        <div class="vocab-list" id="vocabList"></div>
    </div>

    
</body>
</html>"""
        
        # 替换所有document.write调用为直接文本
        import re
        
        def replace_document_write(match):
            key = match.group(1)
            return f"{{t('browser_reader.{key}')}}"
        
        # 替换 <script>document.write(t('key'));</script> 为 {t('key')}
        html = re.sub(r"<script>document\.write\(t\('browser_reader\.([^']+)'\)\);</script>", 
                     lambda m: f"{{t('browser_reader.{m.group(1)}')}}", html)
        
        # 然后在JavaScript中添加一个函数来处理这些占位符
        placeholder_script = """
        <script>
        document.addEventListener('DOMContentLoaded', function() {
            // 替换所有翻译占位符
            function replacePlaceholders() {
                const walker = document.createTreeWalker(
                    document.body,
                    NodeFilter.SHOW_TEXT,
                    null,
                    false
                );

                let node;
                while (node = walker.nextNode()) {
                    const text = node.textContent;
                    if (text.includes('{t(') && text.includes(')}')) {
                        // 替换翻译占位符
                        const newText = text.replace(/{t\('([^']+)'\)}/g, function(match, key) {
                            return t(key);
                        });
                        node.textContent = newText;
                    }
                }
            }

            replacePlaceholders();
        });
        </script>
        """

        # 标题切换脚本
        title_change_script = """
        <script>
        // 保存原始标题
        let originalTitle = document.title;

        // 设置离开时的标题
        const hiddenTitle = "百度一下，你就知道";

        // 监听可见性变化
        document.addEventListener('visibilitychange', function() {
            if (document.hidden) {
                // 页面隐藏时修改标题
                document.title = hiddenTitle;
            } else {
                // 页面恢复可见时还原标题
                document.title = originalTitle;
            }
        });

        // 监听页面关闭/刷新，避免标题被缓存导致还原异常
        window.addEventListener('beforeunload', function() {
            document.title = originalTitle;
        });
        </script>
        """

        # 在</body>前插入脚本
        html = html.replace('</body>', placeholder_script + title_change_script + '</body>')

        # 注入锁屏早期脚本：在 <head> 中先于样式解析执行，若检测到锁屏记录则立即隐藏内容，
        # 避免锁定状态下内容在刷新/重新打开时闪现。同时向 JS 暴露书籍 ID 与锁屏开关。
        try:
            _br_book_id = book_id or title
            _br_book_id_json = json.dumps(_br_book_id)
            _br_book_key_json = json.dumps(book_key or "")
            _offline_library_url_json = json.dumps(offline_library_url or "")
            _page_title_json = json.dumps(title or "")
            _lock_literal = "true" if lock_enabled else "false"
            _api_base_json = json.dumps(api_base_url or "")
            # 真实的硬盘文件路径（用于「加入书库」「查看文件」「单词本同步」等需要绝对路径的场景）
            _file_path_json = json.dumps(file_path or "")
            lock_early_script = (
                '<script>\n'
                '(function(){\n'
                '  try {\n'
                '    window.__BR_BOOK_ID__ = ' + _br_book_id_json + ';\n'
                '    window.__BR_BOOK_KEY__ = ' + _br_book_key_json + ';\n'
                '    window.__BR_OFFLINE_LIBRARY_URL__ = ' + _offline_library_url_json + ';\n'
                '    try {\n'
                '      window.__BR_ACTIVE_BOOK_KEY__ = new URLSearchParams(location.search).get("book") || window.__BR_BOOK_KEY__ || "";\n'
                '    } catch(e) { window.__BR_ACTIVE_BOOK_KEY__ = window.__BR_BOOK_KEY__ || ""; }\n'
                '    window.__BR_BOOK_FILE_PATH__ = ' + _file_path_json + ';\n'
                '    window.__BR_LOCK_ENABLED__ = ' + _lock_literal + ';\n'
                '    window.__BR_API_BASE__ = ' + _api_base_json + ';\n'
                '    var key = "br_lock_v1::" + window.__BR_BOOK_ID__;\n'
                '    var rec = null;\n'
                '    try { rec = JSON.parse(localStorage.getItem(key) || "null"); } catch(e) { rec = null; }\n'
                '    if (rec && rec.locked) { document.documentElement.classList.add("br-locked"); }\n'
                '    try {\n'
                '      var bk = window.__BR_BOOK_KEY__ || window.__BR_BOOK_ID__;\n'
                '      var hist = JSON.parse(localStorage.getItem("readingHistory") || "[]");\n'
                '      hist = hist.filter(function(x){ return String(x.bookId) !== String(bk); });\n'
                '      hist.unshift({ id:String(Date.now()), title:' + _page_title_json + ', type:"network", bookId:bk, readTime:Date.now() });\n'
                '      localStorage.setItem("readingHistory", JSON.stringify(hist.slice(0,50)));\n'
                '    } catch(e) {}\n'
                '    function postTOCToShell() {\n'
                '      if (window.parent === window) { return; }\n'
                '      var hs = document.querySelectorAll("#content h1, #content h2, #content h3");\n'
                '      var items = [];\n'
                '      hs.forEach(function(h) { items.push({ title: (h.textContent || "").trim(), tag: h.tagName.toLowerCase() }); });\n'
                '      window.parent.postMessage({ source:"br-reader", type:"toc", items:items }, "*");\n'
                '    }\n'
                '    function postSearchResults() {\n'
                '      if (window.parent === window) { return; }\n'
                '      var list = document.getElementById("searchResults");\n'
                '      var items = [];\n'
                '      if (list) {\n'
                '        Array.prototype.forEach.call(list.querySelectorAll(".search-result-item"), function(el, i) {\n'
                '          items.push({ index: i, text: (el.textContent || "").trim() });\n'
                '        });\n'
                '      }\n'
                '      window.parent.postMessage({ source:"br-reader", type:"search-results", items:items }, "*");\n'
                '    }\n'
                '    function postBookmarks() {\n'
                '      if (window.parent === window) { return; }\n'
                '      var saved = typeof loadBookArr === "function" ? (loadBookArr("reader_bookmarks") || []) : [];\n'
                '      var items = saved.map(function(b) { return { id:b.id, name:b.name || "", position:Number(b.position) || 0, time:b.time || 0 }; });\n'
                '      window.parent.postMessage({ source:"br-reader", type:"bookmarks", items:items }, "*");\n'
                '    }\n'
                '    function postNotes() {\n'
                '      if (window.parent === window) { return; }\n'
                '      var saved = typeof loadBookArr === "function" ? (loadBookArr("reader_notes") || []) : [];\n'
                '      var items = saved.map(function(n) { return { id:n.id, text:n.text || "", quote:n.quote || "", position:Number(n.position) || 0, time:n.time || "" }; });\n'
                '      window.parent.postMessage({ source:"br-reader", type:"notes", items:items }, "*");\n'
                '    }\n'
                '    function postHighlights() {\n'
                '      if (window.parent === window) { return; }\n'
                '      var saved = typeof loadBookArr === "function" ? (loadBookArr("reader_highlights") || []) : [];\n'
                '      var items = saved.map(function(h) { return { id:h.id, text:h.text || "", position:Number(h.position) || 0, time:h.time || "" }; });\n'
                '      window.parent.postMessage({ source:"br-reader", type:"highlights", items:items }, "*");\n'
                '    }\n'
                '    function postVocab() {\n'
                '      if (window.parent === window) { return; }\n'
                '      var saved = [];\n'
                '      if (typeof loadVocabularyLocal === "function") { saved = loadVocabularyLocal() || []; }\n'
                '      else {\n'
                '        var vk = "reader_vocabulary_" + (window.__BR_BOOK_ID__ || "");\n'
                '        try { saved = JSON.parse(localStorage.getItem(vk) || "[]"); } catch(e) { saved = []; }\n'
                '      }\n'
                '      var items = saved.map(function(v) { return { word:v.word || "", translation:v.translation || "", context:v.context || "", position:Number(v.position) || 0, time:v.time || "" }; });\n'
                '      window.parent.postMessage({ source:"br-reader", type:"vocab", items:items }, "*");\n'
                '    }\n'
                '    function getSpeechVoicesForShell() {\n'
                '      if (typeof speechSynthesis === "undefined") { return []; }\n'
                '      var all = [];\n'
                '      try { all = speechSynthesis.getVoices() || []; } catch(e) { return []; }\n'
                '      var indexed = all.map(function(v, i) { return { v:v, i:i }; });\n'
                '      indexed.sort(function(a, b) {\n'
                '        var az = /^zh/i.test(a.v.lang || "") ? 0 : 1;\n'
                '        var bz = /^zh/i.test(b.v.lang || "") ? 0 : 1;\n'
                '        if (az !== bz) { return az - bz; }\n'
                '        return (a.v.name || "").localeCompare(b.v.name || "");\n'
                '      });\n'
                '      return indexed.map(function(x) {\n'
                '        return { value:String(x.i), label:(x.v.name || "Voice") + " (" + (x.v.lang || "") + ")" + (x.v.default ? " [默认]" : "") };\n'
                '      });\n'
                '    }\n'
                '    function currentSpeechVoiceIndex() {\n'
                '      if (typeof speechSynthesis === "undefined") { return ""; }\n'
                '      var all = [];\n'
                '      try { all = speechSynthesis.getVoices() || []; } catch(e) { return ""; }\n'
                '      var current = null;\n'
                '      try { if (typeof selectedVoice !== "undefined") { current = selectedVoice; } } catch(e) {}\n'
                '      if (!current) { return ""; }\n'
                '      for (var i = 0; i < all.length; i++) {\n'
                '        if (all[i] === current || (current.voiceURI && all[i].voiceURI === current.voiceURI) || (current.name && all[i].name === current.name && all[i].lang === current.lang)) { return String(i); }\n'
                '      }\n'
                '      return "";\n'
                '    }\n'
                '    function installSpeechBridgeHooks() {\n'
                '      if (window.__brSpeechBridgeHooks) { return; }\n'
                '      window.__brSpeechBridgeHooks = true;\n'
                '      try {\n'
                '        var origSpeak = window.speakText;\n'
                '        if (typeof origSpeak === "function") {\n'
                '          window.speakText = function(text, onEnd) {\n'
                '            return origSpeak(text, function(){ if (onEnd) { onEnd(); } setTimeout(postSpeechState, 0); });\n'
                '          };\n'
                '        }\n'
                '      } catch(e) {}\n'
                '      try {\n'
                '        var origStop = window.stopSpeech;\n'
                '        if (typeof origStop === "function") {\n'
                '          window.stopSpeech = function(){ try { origStop(); } finally { setTimeout(postSpeechState, 0); } };\n'
                '        }\n'
                '      } catch(e) {}\n'
                '      try {\n'
                '        if (typeof speechSynthesis !== "undefined") {\n'
                '          if (speechSynthesis.addEventListener) { speechSynthesis.addEventListener("voiceschanged", postSpeechState); }\n'
                '          else if (speechSynthesis.onvoiceschanged) {\n'
                '            var oldHandler = speechSynthesis.onvoiceschanged;\n'
                '            speechSynthesis.onvoiceschanged = function(){ oldHandler(); postSpeechState(); };\n'
                '          }\n'
                '        }\n'
                '      } catch(e) {}\n'
                '    }\n'
                '    function postSpeechState() {\n'
                '      if (window.parent === window) { return; }\n'
                '      var voiceSelect = document.getElementById("voiceSelect");\n'
                '      var voiceOptions = getSpeechVoicesForShell();\n'
                '      var voiceIndex = currentSpeechVoiceIndex();\n'
                '      if (!voiceIndex && voiceSelect) { voiceIndex = voiceSelect.value || ""; }\n'
                '      var statusEl = document.getElementById("speechStatus");\n'
                '      var playbackBtn = document.getElementById("speechPlaybackBtn");\n'
                '      var speaking = !!(playbackBtn && (playbackBtn.classList.contains("active") || (playbackBtn.textContent || "").indexOf("停止") >= 0));\n'
                '      var rateEl = document.getElementById("speechRate");\n'
                '      var pitchEl = document.getElementById("speechPitch");\n'
                '      var statusText = statusEl ? statusEl.textContent : "";\n'
                '      if (!voiceOptions.length && !statusText) { statusText = "未检测到系统语音"; }\n'
                '      window.parent.postMessage({ source:"br-reader", type:"speech-state", state:{\n'
                '        speaking:speaking,\n'
                '        voice:voiceIndex,\n'
                '        voices:voiceOptions,\n'
                '        status:statusText,\n'
                '        rate:rateEl ? rateEl.value : "",\n'
                '        pitch:pitchEl ? pitchEl.value : ""\n'
                '      } }, "*");\n'
                '    }\n'
                '    function postProgressState() {\n'
                '      if (window.parent === window) { return; }\n'
                '      var data = null;\n'
                '      if (typeof getLocalProgressData === "function") { try { data = getLocalProgressData(); } catch(e) { data = null; } }\n'
                '      var h = document.documentElement.scrollHeight - window.innerHeight;\n'
                '      var currentPct = h > 0 ? (window.scrollY / h) * 100 : 0;\n'
                '      var savedPct = data && data.progress !== undefined ? (parseFloat(data.progress) * 100) : currentPct;\n'
                '      var lastSync = localStorage.getItem("lastSyncTime") || "";\n'
                '      if (lastSync) { try { lastSync = new Date(parseInt(lastSync, 10)).toLocaleString(); } catch(e) {} }\n'
                '      var statusEl = document.getElementById("syncStatusText");\n'
                '      var serverEl = document.getElementById("serverAddressText");\n'
                '      var modeEl = document.getElementById("connectionModeText");\n'
                '      var intervalEl = document.getElementById("syncIntervalSelect");\n'
                '      var interval = "";\n'
                '      try { if (typeof syncInterval !== "undefined" && syncInterval) { interval = String(syncInterval); } } catch(e) {}\n'
                '      if (!interval && intervalEl) { interval = intervalEl.value; }\n'
                '      window.parent.postMessage({ source:"br-reader", type:"progress-state", state:{\n'
                '        percent:savedPct,\n'
                '        currentPercent:currentPct,\n'
                '        syncEnabled:localStorage.getItem("progressSyncEnabled") === "true",\n'
                '        backendStatus:statusEl ? statusEl.textContent : "",\n'
                '        lastSync:lastSync,\n'
                '        serverAddress:serverEl ? serverEl.textContent : "",\n'
                '        connectionMode:modeEl ? modeEl.textContent : "",\n'
                '        syncInterval:interval\n'
                '      } }, "*");\n'
                '    }\n'
                '    function postViewState() {\n'
                '      if (window.parent === window) { return; }\n'
                '      var focus = false, wide = false, fullscreen = false;\n'
                '      try { if (typeof isFocusMode !== "undefined") { focus = !!isFocusMode; } } catch(e) {}\n'
                '      try { if (typeof isFullWidthReading !== "undefined") { wide = !!isFullWidthReading; } } catch(e) {}\n'
                '      try { fullscreen = !!(document.fullscreenElement || document.webkitFullscreenElement); } catch(e) {}\n'
                '      window.parent.postMessage({ source:"br-reader", type:"view-state", state:{ focus:focus, wide:wide, fullscreen:fullscreen } }, "*");\n'
                '    }\n'
                '    function postJumpState() {\n'
                '      if (window.parent === window) { return; }\n'
                '      var h = document.documentElement.scrollHeight - window.innerHeight;\n'
                '      var pct = h > 0 ? (window.scrollY / h) * 100 : 0;\n'
                '      var visible = false;\n'
                '      try { if (typeof isMinimapVisible !== "undefined") { visible = !!isMinimapVisible; } } catch(e) {}\n'
                '      if (!visible) {\n'
                '        var mc = document.getElementById("minimapContainer");\n'
                '        visible = !!(mc && !mc.classList.contains("hidden"));\n'
                '      }\n'
                '      window.parent.postMessage({ source:"br-reader", type:"jump-state", state:{ percent:pct, minimapVisible:visible } }, "*");\n'
                '    }\n'
                '    function postThemeState() {\n'
                '      if (window.parent === window) { return; }\n'
                '      var select = document.getElementById("themeSelect");\n'
                '      var options = [];\n'
                '      if (select) {\n'
                '        Array.prototype.forEach.call(select.options, function(o) { options.push({ value:o.value, label:o.textContent || "" }); });\n'
                '      }\n'
                '      window.parent.postMessage({ source:"br-reader", type:"theme-state", state:{ value:select ? select.value : "", options:options } }, "*");\n'
                '    }\n'
                '    function postEncryptedState(message) {\n'
                '      if (window.parent === window) { return; }\n'
                '      var ph = document.getElementById("br-encrypted-book");\n'
                '      var overlay = document.getElementById("brPdfPwdOverlay");\n'
                '      var msgEl = document.getElementById("brPdfPwdMsg");\n'
                '      if (overlay && overlay.style.display !== "none") { overlay.style.display = "none"; }\n'
                '      var text = message || (msgEl ? msgEl.textContent : "") || "";\n'
                '      if (!ph && !message) { text = "本书未加密或已解锁"; }\n'
                '      window.parent.postMessage({ source:"br-reader", type:"encrypted-state", state:{ encrypted:!!ph, message:text } }, "*");\n'
                '    }\n'
                '    function jumpToTOCIndex(idx) {\n'
                '      var hs = document.querySelectorAll("#content h1, #content h2, #content h3");\n'
                '      var h = hs[idx];\n'
                '      if (h) { h.scrollIntoView({ behavior:"smooth", block:"start" }); }\n'
                '    }\n'
                '    function markShellEmbedded() {\n'
                '      try { if (window.parent !== window && document.body) { document.body.classList.add("br-shell-embedded"); } } catch(e) {}\n'
                '    }\n'
                '    if (document.readyState === "loading") { document.addEventListener("DOMContentLoaded", markShellEmbedded); }\n'
                '    else { markShellEmbedded(); }\n'
                '    window.addEventListener("message", function(ev) {\n'
                '      var d = ev && ev.data;\n'
                '      if (!d || d.source !== "br-app-shell") { return; }\n'
                '      markShellEmbedded();\n'
                '      try {\n'
                '        if (d.action === "fontDown") { changeFontSize(-2); }\n'
                '        else if (d.action === "fontUp") { changeFontSize(2); }\n'
                '        else if (d.action === "lock") { if (typeof window.__brLockTrigger === "function") { window.__brLockTrigger(); } }\n'
                '        else if (d.action === "escape") { var sm = document.getElementById("brSetPwdModal"); if (sm && sm.classList.contains("show")) { sm.classList.remove("show"); var mm = document.getElementById("brSetPwdMsg"); if (mm) { mm.textContent = ""; } } }\n'
                '        else if (d.action === "boss-toggle") { if (typeof window.__brToggleBossMode === "function") { window.__brToggleBossMode(); } }\n'
                '        else if (d.action === "settings") { toggleFontSettings(); }\n'
                '        else if (d.action === "legacyToolbar") { if (document.body) { document.body.classList.toggle("br-legacy-toolbar"); } }\n'
                '        else if (d.action === "editor") {\n'
                '          var opened = false;\n'
                '          try { if (typeof window.__brOpenEditor === "function") { window.__brOpenEditor(); opened = true; } } catch(e) {}\n'
                '          if (!opened) {\n'
                '            var fab = document.getElementById("brEditFab");\n'
                '            if (fab && typeof fab.click === "function") { fab.click(); opened = true; }\n'
                '          }\n'
                '          window.parent.postMessage({ source:"br-reader", type:"editor-state", available:opened, message:opened ? "编辑器已打开" : "编辑器入口不可用，请重新打开本书" }, "*");\n'
                '        }\n'
                '        else if (d.action === "encrypted-request") { postEncryptedState(); }\n'
                '        else if (d.action === "unlock-book") {\n'
                '          var overlay = document.getElementById("brPdfPwdOverlay");\n'
                '          var input = document.getElementById("brPdfPwdInput");\n'
                '          var okBtn = document.getElementById("brPdfPwdOk");\n'
                '          if (overlay) { overlay.style.display = "none"; }\n'
                '          if (input && okBtn && typeof okBtn.click === "function") {\n'
                '            input.value = d.value || "";\n'
                '            okBtn.click();\n'
                '          }\n'
                '          setTimeout(function(){ postEncryptedState(document.getElementById("br-encrypted-book") ? "" : "解锁成功"); }, 1600);\n'
                '        }\n'
                '        else if (d.action === "downloadTxt") { if (typeof downloadBookAsTxt === "function") { downloadBookAsTxt(); } }\n'
                '        else if (d.action === "print") { if (typeof printContent === "function") { printContent(); } else { window.print(); } }\n'
                '        else if (d.action === "autoScrollPanel") { if (typeof toggleAutoScrollPanel === "function") { toggleAutoScrollPanel(); } }\n'
                '        else if (d.action === "paginationSettings") { if (typeof togglePaginationSettings === "function") { togglePaginationSettings(); } }\n'
                '        else if (d.action === "toc") { toggleTOC(); }\n'
                '        else if (d.action === "toc-request") { postTOCToShell(); }\n'
                '        else if (d.action === "toc-jump") { jumpToTOCIndex(parseInt(d.value, 10) || 0); }\n'
                '        else if (d.action === "search-run") {\n'
                '          var si = document.getElementById("searchInput");\n'
                '          if (si) { si.value = d.value || ""; }\n'
                '          if (typeof window.searchText === "function") { window.searchText(); }\n'
                '          postSearchResults();\n'
                '        }\n'
                '        else if (d.action === "search-goto") { var gi = parseInt(d.value, 10) || 0; if (typeof window.gotoSearchResult === "function") { window.gotoSearchResult(gi); } else if (typeof window.highlightSearchResult === "function") { window.highlightSearchResult(gi); } }\n'
                '        else if (d.action === "searchNext") { window.searchNext(); }\n'
                '        else if (d.action === "bookmarks-request") { postBookmarks(); }\n'
                '        else if (d.action === "bookmark-add") {\n'
                '          if (typeof checkPermission !== "function" || checkPermission("bookmark.write")) {\n'
                '            var savedBm = typeof loadBookArr === "function" ? (loadBookArr("reader_bookmarks") || []) : [];\n'
                '            var newBm = { id:Date.now(), name:d.value || ("书签" + (savedBm.length + 1)), position:Math.floor(window.scrollY), time:Date.now() };\n'
                '            savedBm.push(newBm);\n'
                '            if (typeof saveBookArr === "function") { saveBookArr("reader_bookmarks", savedBm); }\n'
                '            if (typeof updateBookmarksList === "function") { updateBookmarksList(); }\n'
                '            if (typeof scheduleAnnotationSync === "function") { scheduleAnnotationSync(); }\n'
                '          }\n'
                '          postBookmarks();\n'
                '        }\n'
                '        else if (d.action === "bookmark-delete") {\n'
                '          var bmId = Number(d.value);\n'
                '          if (typeof deleteBookmark === "function") { deleteBookmark(bmId); }\n'
                '          else if (typeof loadBookArr === "function" && typeof saveBookArr === "function") {\n'
                '            saveBookArr("reader_bookmarks", (loadBookArr("reader_bookmarks") || []).filter(function(b){ return b.id !== bmId; }));\n'
                '          }\n'
                '          if (typeof scheduleAnnotationSync === "function") { scheduleAnnotationSync(); }\n'
                '          postBookmarks();\n'
                '        }\n'
                '        else if (d.action === "bookmark-jump") { window.scrollTo({ top:Number(d.value) || 0, behavior:"smooth" }); }\n'
                '        else if (d.action === "notes-request") { postNotes(); }\n'
                '        else if (d.action === "note-add") {\n'
                '          var noteInput = document.getElementById("noteInput");\n'
                '          if (noteInput) { noteInput.value = d.value || ""; }\n'
                '          if (typeof addNote === "function") { addNote(); }\n'
                '          else if (d.value && typeof loadBookArr === "function" && typeof saveBookArr === "function") {\n'
                '            var notesNow = loadBookArr("reader_notes") || [];\n'
                '            notesNow.push({ id:Date.now(), quote:"", text:d.value, position:Math.floor(window.scrollY), time:new Date().toLocaleString() });\n'
                '            saveBookArr("reader_notes", notesNow);\n'
                '            if (typeof updateNotesList === "function") { updateNotesList(); }\n'
                '          }\n'
                '          if (typeof scheduleAnnotationSync === "function") { scheduleAnnotationSync(); }\n'
                '          postNotes();\n'
                '        }\n'
                '        else if (d.action === "note-delete") {\n'
                '          var noteId = Number(d.value);\n'
                '          if (typeof deleteNote === "function") { deleteNote(noteId); }\n'
                '          else if (typeof loadBookArr === "function" && typeof saveBookArr === "function") {\n'
                '            saveBookArr("reader_notes", (loadBookArr("reader_notes") || []).filter(function(n){ return n.id !== noteId; }));\n'
                '          }\n'
                '          if (typeof scheduleAnnotationSync === "function") { scheduleAnnotationSync(); }\n'
                '          postNotes();\n'
                '        }\n'
                '        else if (d.action === "note-jump") { window.scrollTo({ top:Number(d.value) || 0, behavior:"smooth" }); }\n'
                '        else if (d.action === "highlights-request") { postHighlights(); }\n'
                '        else if (d.action === "highlight-add") {\n'
                '          if (typeof addHighlight === "function") { addHighlight(); }\n'
                '          if (typeof scheduleAnnotationSync === "function") { scheduleAnnotationSync(); }\n'
                '          postHighlights();\n'
                '        }\n'
                '        else if (d.action === "highlight-delete") {\n'
                '          var hlId = Number(d.value);\n'
                '          if (typeof deleteHighlight === "function") { deleteHighlight(hlId); }\n'
                '          else if (typeof loadBookArr === "function" && typeof saveBookArr === "function") {\n'
                '            saveBookArr("reader_highlights", (loadBookArr("reader_highlights") || []).filter(function(h){ return h.id !== hlId; }));\n'
                '          }\n'
                '          if (typeof scheduleAnnotationSync === "function") { scheduleAnnotationSync(); }\n'
                '          postHighlights();\n'
                '        }\n'
                '        else if (d.action === "highlight-jump") {\n'
                '          var hid = d.value;\n'
                '          var mark = document.querySelector(\'.highlight[data-id="\' + hid + \'"]\');\n'
                '          if (mark) { mark.scrollIntoView({ behavior:"smooth", block:"center" }); }\n'
                '          else if (typeof loadBookArr === "function") {\n'
                '            var found = (loadBookArr("reader_highlights") || []).filter(function(h){ return String(h.id) === String(hid); })[0];\n'
                '            if (found) { window.scrollTo({ top:Number(found.position) || 0, behavior:"smooth" }); }\n'
                '          }\n'
                '        }\n'
                '        else if (d.action === "highlightPrev") { if (typeof jumpToHighlight === "function") { jumpToHighlight(-1); } }\n'
                '        else if (d.action === "highlightNext") { if (typeof jumpToHighlight === "function") { jumpToHighlight(1); } }\n'
                '        else if (d.action === "vocab-request") {\n'
                '          if (typeof syncVocabFromServer === "function") { syncVocabFromServer(); }\n'
                '          postVocab();\n'
                '          setTimeout(postVocab, 600);\n'
                '        }\n'
                '        else if (d.action === "vocab-add") {\n'
                '          var word = String(d.value || ""), trans = "";\n'
                '          try { var pv = JSON.parse(d.value || "{}"); word = pv.word || ""; trans = pv.translation || ""; } catch(e) {}\n'
                '          if (word && typeof addVocabCore === "function") { addVocabCore(word, trans); }\n'
                '          postVocab();\n'
                '        }\n'
                '        else if (d.action === "vocab-delete") {\n'
                '          var vi = parseInt(d.value, 10) || 0;\n'
                '          if (typeof deleteVocab === "function") { deleteVocab(vi); }\n'
                '          postVocab();\n'
                '        }\n'
                '        else if (d.action === "vocab-jump") { window.scrollTo({ top:Number(d.value) || 0, behavior:"smooth" }); }\n'
                '        else if (d.action === "speech-request") {\n'
                '          installSpeechBridgeHooks();\n'
                '          if (!window.__brSpeechInitialized) {\n'
                '            if (typeof initSpeech === "function") { initSpeech(); }\n'
                '            window.__brSpeechInitialized = true;\n'
                '          }\n'
                '          postSpeechState();\n'
                '          setTimeout(postSpeechState, 300);\n'
                '          setTimeout(postSpeechState, 1200);\n'
                '        }\n'
                '        else if (d.action === "speech-toggle") {\n'
                '          installSpeechBridgeHooks();\n'
                '          if (typeof toggleSpeechPlayback === "function") { toggleSpeechPlayback(); }\n'
                '          setTimeout(postSpeechState, 80);\n'
                '        }\n'
                '        else if (d.action === "speech-stop") {\n'
                '          installSpeechBridgeHooks();\n'
                '          if (typeof stopSpeech === "function") { stopSpeech(); }\n'
                '          setTimeout(postSpeechState, 80);\n'
                '        }\n'
                '        else if (d.action === "speech-voice") {\n'
                '          var allVoices = [];\n'
                '          try { if (typeof speechSynthesis !== "undefined") { allVoices = speechSynthesis.getVoices() || []; } } catch(e) {}\n'
                '          var voiceIdx = parseInt(d.value, 10);\n'
                '          if (isFinite(voiceIdx)) {\n'
                '            try { if (typeof selectedVoice !== "undefined") { selectedVoice = allVoices[voiceIdx] || null; } } catch(e) {}\n'
                '          } else {\n'
                '            try { if (typeof selectedVoice !== "undefined") { selectedVoice = null; } } catch(e) {}\n'
                '          }\n'
                '          if (typeof changeVoice === "function") { changeVoice(d.value); }\n'
                '          postSpeechState();\n'
                '        }\n'
                '        else if (d.action === "speech-rate") {\n'
                '          var srEl = document.getElementById("speechRate");\n'
                '          if (srEl) { srEl.value = d.value || "1"; }\n'
                '          if (typeof changeSpeechRate === "function") { changeSpeechRate(d.value); }\n'
                '          postSpeechState();\n'
                '        }\n'
                '        else if (d.action === "speech-pitch") {\n'
                '          var spEl = document.getElementById("speechPitch");\n'
                '          if (spEl) { spEl.value = d.value || "1"; }\n'
                '          if (typeof changeSpeechPitch === "function") { changeSpeechPitch(d.value); }\n'
                '          postSpeechState();\n'
                '        }\n'
                '        else if (d.action === "progress-sync-now") {\n'
                '          if (typeof manualSync === "function") { manualSync(); }\n'
                '          setTimeout(postProgressState, 200);\n'
                '        }\n'
                '        else if (d.action === "progress-request") { postProgressState(); }\n'
                '        else if (d.action === "progress-save") {\n'
                '          var sh = document.documentElement.scrollHeight || document.body.scrollHeight || 1;\n'
                '          var maxScroll = Math.max(sh - window.innerHeight, 1);\n'
                '          var pd = Math.min(1, Math.max(0, window.scrollY / maxScroll));\n'
                '          if (typeof setLocalProgressData === "function") {\n'
                '            setLocalProgressData({ progress:pd.toFixed(15), scrollTop:window.scrollY, scrollHeight:sh, timestamp:Date.now() });\n'
                '          }\n'
                '          if (typeof manualSync === "function") { manualSync(); }\n'
                '          setTimeout(postProgressState, 150);\n'
                '        }\n'
                '        else if (d.action === "progress-reload") {\n'
                '          if (typeof loadBookProgress === "function") { loadBookProgress(); }\n'
                '          setTimeout(postProgressState, 300);\n'
                '        }\n'
                '        else if (d.action === "progress-jump") {\n'
                '          var pct = Math.min(100, Math.max(0, parseFloat(d.value) || 0));\n'
                '          var jumpH = document.documentElement.scrollHeight - window.innerHeight;\n'
                '          window.scrollTo({ top:(jumpH > 0 ? jumpH * pct / 100 : 0), behavior:"smooth" });\n'
                '          setTimeout(postProgressState, 300);\n'
                '        }\n'
                '        else if (d.action === "progress-sync-toggle") {\n'
                '          if (typeof toggleProgressSyncEnabled === "function") { toggleProgressSyncEnabled(); }\n'
                '          postProgressState();\n'
                '        }\n'
                '        else if (d.action === "progress-sync-interval") {\n'
                '          var v = parseInt(d.value, 10);\n'
                '          if (!isNaN(v) && typeof changeSyncInterval === "function") { changeSyncInterval(String(v)); }\n'
                '          postProgressState();\n'
                '        }\n'
                '        else if (d.action === "progress-sync-settings") {\n'
                '          if (typeof updateProgressSyncUI === "function") { updateProgressSyncUI(); }\n'
                '          if (typeof updateServerConnectionInfo === "function") { updateServerConnectionInfo(); }\n'
                '          postProgressState();\n'
                '        }\n'
                '        else if (d.action === "search") { toggleSearch(); }\n'
                '        else if (d.action === "top") { scrollToTop(); }\n'
                '        else if (d.action === "bottom") { scrollToBottom(); }\n'
                '        else if (d.action === "view-request") { postViewState(); }\n'
                '        else if (d.action === "jump-request") { postJumpState(); }\n'
                '        else if (d.action === "jump-to") {\n'
                '          var pct = Math.min(100, Math.max(0, parseFloat(d.value) || 0));\n'
                '          var jumpInput = document.getElementById("positionJumpInputModal");\n'
                '          if (jumpInput) { jumpInput.value = pct.toFixed(2); }\n'
                '          if (typeof jumpToPositionFromModal === "function") { jumpToPositionFromModal(); }\n'
                '          else {\n'
                '            var mh = document.documentElement.scrollHeight - window.innerHeight;\n'
                '            window.scrollTo({ top:(mh > 0 ? mh * pct / 100 : 0), behavior:"smooth" });\n'
                '          }\n'
                '          setTimeout(postJumpState, 350);\n'
                '          setTimeout(postJumpState, 900);\n'
                '          setTimeout(postJumpState, 1600);\n'
                '        }\n'
                '        else if (d.action === "minimap-toggle") {\n'
                '          if (typeof toggleMinimap === "function") { toggleMinimap(); }\n'
                '          setTimeout(postJumpState, 150);\n'
                '        }\n'
                '        else if (d.action === "focus") {\n'
                '          if (typeof toggleFocusMode === "function") { toggleFocusMode(); }\n'
                '          setTimeout(postViewState, 100);\n'
                '        }\n'
                '        else if (d.action === "fullscreen") {\n'
                '          if (typeof toggleFullscreen === "function") { toggleFullscreen(); }\n'
                '          setTimeout(postViewState, 150);\n'
                '        }\n'
                '        else if (d.action === "fullWidth") {\n'
                '          if (typeof toggleFullWidthReading === "function") { toggleFullWidthReading(); }\n'
                '          setTimeout(postViewState, 100);\n'
                '        }\n'
                '        else if (d.action === "theme-request") { postThemeState(); }\n'
                '        else if (d.action === "themeManager") { if (typeof showThemeManager === "function") { showThemeManager(); } }\n'
                '        else if (d.action === "theme") {\n'
                '          if (typeof changeTheme === "function") { changeTheme(d.value); }\n'
                '          setTimeout(postThemeState, 80);\n'
                '        }\n'
                '        else if (d.action === "lineDown" || d.action === "lineUp") {\n'
                '          var li = document.getElementById("lineHeightInput");\n'
                '          if (li) {\n'
                '            var lv = parseFloat(li.value) || 1.8;\n'
                '            lv = d.action === "lineUp" ? Math.min(2.5, lv + 0.1) : Math.max(1.2, lv - 0.1);\n'
                '            li.value = String(lv);\n'
                '            changeLineHeight(lv);\n'
                '          }\n'
                '        }\n'
                '      } catch(e) {}\n'
                '    });\n'
                '  } catch(e) {}\n'
                '})();\n'
                '</script>\n'
            )
            html = html.replace('<head>', '<head>' + lock_early_script + _startup_early_js, 1)
        except Exception as _lock_e:
            logger.warning(f"注入锁屏早期脚本失败: {_lock_e}")

        # 局域网 / 响应式 / 在线离线并存资源（桌面端零影响）
        # 采用注入方式而非改写上万行的主模板；失败时静默降级为原有页面
        try:
            from src.utils.reader_web import (
                RESPONSIVE_CSS, MOBILE_HTML, render_reader_web_js,
                SCROLL_NAV_CSS, SCROLL_NAV_HTML, SCROLL_NAV_JS,
            )
            web_css, web_html, web_js = RESPONSIVE_CSS, MOBILE_HTML, render_reader_web_js()
            scroll_css, scroll_html, scroll_js = SCROLL_NAV_CSS, SCROLL_NAV_HTML, SCROLL_NAV_JS
        except Exception as _web_e:
            logger.warning(f"载入浏览器阅读器 Web 适配资源失败，沿用原页面: {_web_e}")
            web_css = web_html = web_js = ""
            scroll_css = scroll_html = scroll_js = ""

        # 注入增强功能（CSS / HTML / JS）
        html = html.replace('</style>', scroll_css + EXTRA_READER_CSS + LOCK_SCREEN_CSS + SYNC_CSS + web_css + _sg_css + '</style>', 1)
        # 嵌入统一外壳时隐藏旧工具栏的「独立兜底」脚本。
        # 原 markShellEmbedded 依赖一大段 IIFE，任何中途异常/时序问题都会让它失效，
        # 表现为从书库再次进入阅读时旧工具栏与统一工具栏同时出现（两套菜单）。
        # 这段脚本零依赖、幂等：body 存在即加 class；并监听 shell 消息再次兜底。
        _shell_embed_fallback = (
            '<script>(function(){'
            'function mark(){try{if(window.parent!==window&&document.body){'
            'document.body.classList.add("br-shell-embedded");}}catch(e){}}'
            'if(document.readyState==="loading"){document.addEventListener("DOMContentLoaded",mark);}'
            'else{mark();}'
            'setTimeout(mark,0);setTimeout(mark,300);setTimeout(mark,1200);'
            'window.addEventListener("message",function(ev){'
            'try{var d=ev&&ev.data;if(d&&d.source==="br-app-shell"){mark();}}catch(e){}});'
            '})();</script>'
        )
        html = html.replace(
            '</body>',
            _shell_embed_fallback
            + scroll_html + EXTRA_READER_HTML + SYNC_HTML + web_html + _sg_html
            + '<script>' + EXTRA_READER_JS + '</script>'
            + '<script>' + LOCK_SCREEN_JS + '</script>'
            + '<script>' + SYNC_JS + '</script>'
            + '<script>' + ENCRYPTED_PDF_JS + '</script>'
            + ('<script>' + scroll_js + '</script>' if scroll_js else '')
            + ('<script>' + web_js + '</script>' if web_js else '')
            + ('<script>' + _sg_js + '</script>' if _sg_js else '')
            + '</body>', 1)
        

        # Python端翻译处理 - 替换所有{t('browser_reader.xxx')}占位符
        def get_translation(key):
            keys = key.split('.')
            value = BrowserReader.get_translations()
            for k in keys:
                value = value.get(k) if isinstance(value, dict) else None
                if value is None:
                    break
            return value or key
        
        # 使用正则表达式替换所有翻译占位符
        html = re.sub(r"\{t\('([^']+)'\)\}", lambda m: get_translation(m.group(1)), html)
        
        return html

    
    # ----------------------------------------------------------------------
    # 二进制电子书（epub/mobi/azw/azw3/pdf）后端解析支持
    # ----------------------------------------------------------------------
    @staticmethod
    def _run_coro(coro):
        """在独立线程中运行协程，避免与已有事件循环（如 Textual 主循环）冲突。"""
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            return ex.submit(lambda: asyncio.run(coro)).result()

    @staticmethod
    def _content_text_to_html(content: str) -> str:
        """
        将纯文本内容转换为阅读器 HTML（章节标题 -> h1/h2/h3，段落 -> p）。
        与 .txt 解析保持同一套章节识别逻辑，确保目录/朗读/缩略图一致。
        """
        chapter_patterns = [
            r'^第[零一二三四五六七八九十百千万\d]+\s*[章节回篇部页]',
            r'^Chapter\s*\d+',
            r'^Part\s*\d+',
            r'^第\d+\s*[章节回篇部页]',
            r'^[（\(]\s*\d+\s*[）\)]',
            r'^\[\d+\]',
            r'^\d+[\.、)\）]\s*\S',
            r'^[零一二三四五六七八九十百千万]+、',
            r'^[一二三四五六七八九十]+、',
            r'^\d+[\.、\s]+[^\s]+',
            r'^卷[一二三四五六七八九十百千万\d]+',
            r'^篇[一二三四五六七八九十百千万\d]+',
            r'^序\s*[言章篇页]',
            r'^前\s*言',
            r'^引\s*言',
            r'^楔\s*子',
            r'^尾声',
            r'^后记',
            r'^【.*】',
            r'^\[.*\]',
            r'^<.*>',
            r'^=+\s*.*\s*=+',
            r'^-+\s*.*\s*-',
        ]
        import re
        paragraphs = content.split('\n')
        html_content = ''
        for para in paragraphs:
            para = para.strip()
            if not para:
                continue
            is_chapter = False
            for pattern in chapter_patterns:
                if re.match(pattern, para, re.IGNORECASE):
                    if re.match(r'^第[零一二三四五六七八九十百千万\d]+\s*[章节回篇部页]', para) or re.match(r'^Chapter\s*\d+', para, re.IGNORECASE) or re.match(r'^卷[一二三四五六七八九十百千万\d]+', para):
                        html_content += f'<h1>{_html_escape(para)}</h1>'
                    elif re.match(r'^第\d+\s*[章节回篇部页]', para) or re.match(r'^Part\s*\d+', para, re.IGNORECASE) or re.match(r'^篇[一二三四五六七八九十百千万\d]+', para):
                        html_content += f'<h2>{_html_escape(para)}</h2>'
                    else:
                        html_content += f'<h3>{_html_escape(para)}</h3>'
                    is_chapter = True
                    break
            if not is_chapter:
                html_content += f'<p>{_html_escape(para)}</p>'

        # 未识别到章节标题且段落较多时，按固定间隔自动分段
        if '<h1>' not in html_content and '<h2>' not in html_content and '<h3>' not in html_content:
            paragraph_count = html_content.count('<p>')
            if paragraph_count > 20:
                paragraphs_with_chapters = html_content.split('<p>')
                html_content_new = ''
                chapter_num = 1
                for i, para in enumerate(paragraphs_with_chapters):
                    if i == 0:
                        continue
                    if (i - 1) % 10 == 0 and i > 1:
                        html_content_new += f'<h3>章节 {chapter_num}</h3>'
                        chapter_num += 1
                    if para:
                        html_content_new += f'<p>{para}'
                html_content = html_content_new
        return html_content

    @staticmethod
    def _chapters_to_html(chapters) -> str:
        """
        将解析器的 chapters（[{title, content}]）转换为阅读器 HTML。
        章节标题按层级映射为 h1/h2/h3，正文按换行拆为段落。
        """
        import re
        html = ""
        for ch in (chapters or []):
            title = (ch.get("title") or "").strip()
            body = (ch.get("content") or "").strip()
            level = 3
            if (re.match(r'^第[零一二三四五六七八九十百千万\d]+\s*[章节回篇部]', title, re.IGNORECASE)
                    or re.match(r'^Chapter', title, re.IGNORECASE)
                    or re.match(r'^卷', title, re.IGNORECASE)):
                level = 1
            elif (re.match(r'^第\d+\s*[章节回篇部]', title, re.IGNORECASE)
                  or re.match(r'^Part', title, re.IGNORECASE)
                  or re.match(r'^篇', title, re.IGNORECASE)):
                level = 2
            if title:
                html += f'<h{level}>{_html_escape(title)}</h{level}>'
            for para in body.split('\n'):
                para = para.strip()
                if para:
                    html += f'<p>{_html_escape(para)}</p>'
        return html

    @staticmethod
    def _parsed_result_to_html(parsed: Dict[str, Any]) -> str:
        """
        把解析结果转为阅读器 HTML：
        - 若正文 content 仍保留换行（如 PDF/TXT），优先用它转换（章节标题即真实文本行）；
        - 若 content 已被解析器合并换行（如 EPUB/MOBI/AZW 的 _clean_text_content），
          则改用结构化 chapters 还原标题层级。
        """
        chapters = parsed.get("chapters") or []
        content = parsed.get("content", "")
        if content and "\n" in content:
            return BrowserReader._content_text_to_html(content)
        if chapters:
            html = BrowserReader._chapters_to_html(chapters)
            if html.strip():
                return html
        return BrowserReader._content_text_to_html(content)

    @staticmethod
    def _parse_book_to_html(file_path: str, password: Optional[str] = None) -> Dict[str, Any]:
        """
        用后端解析器把二进制书籍转为阅读器 HTML。

        Returns:
            {
                "need_password": bool,   # 加密 PDF 且未提供/密码错误
                "html": str,             # 解析出的 HTML（need_password 时为 ""）
                "title": str,
                "author": str,
                "error": str,
            }
        """
        ext = Path(file_path).suffix.lower()

        # 加密 PDF：先判断是否需要密码
        if ext == ".pdf":
            try:
                from src.parsers.pdf_encrypt_parser import PdfEncryptParser
                if PdfEncryptParser.is_encrypted_pdf(file_path):
                    if not password:
                        return {"need_password": True, "title": Path(file_path).stem, "author": "", "html": "", "error": ""}
                    try:
                        parsed = BrowserReader._run_coro(
                            PdfEncryptParser().parse(file_path, provided_password=password)
                        )
                    except Exception as e:  # noqa: BLE001
                        logger.warning(f"用密码解析加密PDF失败: {e}")
                        return {"need_password": True, "title": Path(file_path).stem,
                                "author": "", "html": "", "error": "密码错误或无权限"}
                    return {
                        "need_password": False,
                        "html": BrowserReader._parsed_result_to_html(parsed),
                        "title": parsed.get("title", ""),
                        "author": parsed.get("author", ""),
                        "error": "",
                    }
            except Exception as e:  # noqa: BLE001
                logger.debug(f"检测PDF加密状态失败: {e}")

        # 其余格式（未加密 PDF / epub / mobi / azw / azw3）走解析器工厂
        try:
            from src.parsers.parser_factory import parser_factory
            parser = parser_factory.get_parser(file_path)
            if parser is None:
                return {"need_password": False, "html": "", "title": "", "author": "",
                        "error": f"不支持的格式: {ext}"}
            parsed = BrowserReader._run_coro(parser.parse(file_path))
            html = BrowserReader._parsed_result_to_html(parsed)
            if not html.strip():
                html = f"<p>无法提取有效文本内容：{_html_escape(Path(file_path).name)}</p>"
            return {
                "need_password": False,
                "html": html,
                "title": parsed.get("title", ""),
                "author": parsed.get("author", ""),
                "error": "",
            }
        except Exception as e:  # noqa: BLE001
            logger.error(f"后端解析书籍失败: {e}", exc_info=True)
            return {"need_password": False, "html": "", "title": "", "author": "", "error": str(e)}

    @staticmethod
    def _read_binary_book(file_path: str, pdf_password: Optional[str] = None) -> str:
        """二进制电子书：后端解析为 HTML；加密 PDF 未给密码时返回占位符供前端弹框。"""
        try:
            result = BrowserReader._parse_book_to_html(file_path, password=pdf_password)
        except Exception as e:  # noqa: BLE001
            logger.error(f"浏览器阅读器解析二进制书籍失败: {e}", exc_info=True)
            return f"<p>解析书籍失败：{_html_escape(str(e))}</p>"
        if result.get("need_password"):
            return BrowserReader._encrypted_placeholder_html(file_path)
        if result.get("error") and not (result.get("html") or "").strip():
            return f"<p>解析书籍失败：{_html_escape(result['error'])}</p>"
        return result.get("html") or f"<p>无法读取文件：{_html_escape(file_path)}</p>"

    @staticmethod
    def _encrypted_placeholder_html(file_path: str) -> str:
        """加密 PDF 占位符：隐藏标记供前端检测，并给出友好提示。"""
        return (
            '<div id="br-encrypted-book" data-needs-password="1" '
            f'data-book-key="{_html_escape(book_key_for_path(file_path))}" style="display:none"></div>'
            '<div class="br-encrypted-msg" style="padding:48px;text-align:center;color:inherit;opacity:.8;">'
            '🔒 本书已加密，正在请求解锁…</div>'
        )

    @staticmethod
    def open_book_content_json(path: str, password: Optional[str] = None) -> Dict[str, Any]:
        """
        供后端接口 /open_book_content 调用：解析指定书籍并返回 JSON。
        前端在检测到加密占位符后，弹框收集密码再次请求本接口。
        """
        try:
            if not path or not os.path.exists(path):
                return {"success": False, "error": "文件不存在"}
            res = BrowserReader._parse_book_to_html(path, password=password)
            return {
                "success": True,
                "need_password": bool(res.get("need_password")),
                "error": res.get("error", ""),
                "title": res.get("title", ""),
                "author": res.get("author", ""),
                "html": res.get("html", ""),
            }
        except Exception as e:  # noqa: BLE001
            logger.error(f"open_book_content 失败: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    @staticmethod
    def read_file_content(file_path: str, pdf_password: Optional[str] = None) -> str:
        """
        读取文件内容
        
        Args:
            file_path: 文件路径
            
        Returns:
            文件内容
        """
        # 先按扩展名路由：二进制电子书格式直接交由后端解析器处理
        # （必须在 open(...encoding='utf-8') 之前，否则二进制读取会触发
        #  UnicodeDecodeError 并被后续的 gbk 兜底逻辑当成纯文本处理）
        ext = Path(file_path).suffix.lower()
        if ext in _BROWSER_READER_BINARY_FORMATS:
            return BrowserReader._read_binary_book(file_path, pdf_password)

        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                content = f.read()

                # 根据文件扩展名处理内容
                if ext == '.txt':
                    # TXT文件：智能识别章节标题并转换为HTML
                    paragraphs = content.split('\n')
                    html_content = ''

                    # 常见的章节标题模式
                    chapter_patterns = [
                        r'^第[零一二三四五六七八九十百千万\d]+\\s*[章节回篇部页]',  # 添加了 \\s* 以匹配可能存在的空格
                        r'^Chapter\\s*\\d+',
                        r'^Part\\s*\\d+',
                        r'^第\\d+\\s*[章节回篇部页]',  # 添加了 \\s* 以匹配可能存在的空格
                        r'^[（\(]\s*\d+\s*[）\)]',          # (12) / （12） 括号章节（可带描述）
                        r'^\[\d+\]',                        # [12] 方括号章节（可带描述）
                        r'^\d+[\.、)\）]\s*\S',             # 12. / 12、 / 12) 带描述的章节
                        r'^[零一二三四五六七八九十百千万]+、',
                        r'^[一二三四五六七八九十]+、',
                        r'^\\d+[\\.、\\s]+[^\\s]+',
                        r'^卷[一二三四五六七八九十百千万\\d]+',
                        r'^篇[一二三四五六七八九十百千万\\d]+',
                        r'^序\\s*[言章篇页]',
                        r'^前\\s*言',
                        r'^引\\s*言',
                        r'^楔\\s*子',
                        r'^尾声',
                        r'^后记',
                        r'^【.*】',
                        r'^\\[.*\\]',
                        r'^<.*>',
                        r'^=+\\s*.*\\s*=+',  # Markdown风格的h1
                        r'^-+\\s*.*\\s*-',   # Markdown风格的h2
                    ]

                    import re

                    for para in paragraphs:
                        para = para.strip()
                        if not para:
                            continue

                        # 检查是否是章节标题
                        is_chapter = False
                        for pattern in chapter_patterns:
                            if re.match(pattern, para, re.IGNORECASE):
                                # 判断标题级别
                                if re.match(r'^第[零一二三四五六七八九十百千万\d]+\\s*[章节回篇部页]', para) or re.match(r'^Chapter\\s*\\d+', para, re.IGNORECASE) or re.match(r'^卷[一二三四五六七八九十百千万\\d]+', para):
                                    html_content += f'<h1>{para}</h1>'
                                elif re.match(r'^第\\d+\\s*[章节回篇部页]', para) or re.match(r'^Part\\s*\\d+', para, re.IGNORECASE) or re.match(r'^篇[一二三四五六七八九十百千万\\d]+', para):
                                    html_content += f'<h2>{para}</h2>'
                                elif re.match(r'^[零一二三四五六七八九十]+、', para) or re.match(r'^[一二三四五六七八九十]+、', para):
                                    html_content += f'<h3>{para}</h3>'
                                else:
                                    html_content += f'<h3>{para}</h3>'
                                is_chapter = True
                                break

                        if not is_chapter:
                            html_content += f'<p>{para}</p>'

                    # 如果没有识别到任何章节标题，尝试自动分段
                    if '<h1>' not in html_content and '<h2>' not in html_content and '<h3>' not in html_content:
                        # 统计段落数量
                        paragraph_count = html_content.count('<p>')
                        logger.info(f'未识别到章节标题，共有 {paragraph_count} 个段落')

                        # 如果段落数量大于20，尝试按照固定间隔添加章节标记
                        if paragraph_count > 20:
                            logger.info('段落数量较多，尝试自动分段')
                            paragraphs_with_chapters = html_content.split('<p>')
                            html_content_new = ''

                            # 每10个段落添加一个章节标题
                            chapter_num = 1
                            for i, para in enumerate(paragraphs_with_chapters):
                                if i == 0:
                                    continue  # 跳过第一个空段落

                                # 每10个段落添加章节标记
                                if (i - 1) % 10 == 0 and i > 1:
                                    html_content_new += f'<h3>章节 {chapter_num}</h3>'
                                    chapter_num += 1

                                if para:
                                    html_content_new += f'<p>{para}'

                            html_content = html_content_new

                    return html_content
                    
                elif ext == '.md':
                    # Markdown文件：智能识别章节标题并转换为HTML
                    paragraphs = content.split('\n')
                    html_content = ''

                    # 常见的章节标题模式
                    chapter_patterns = [
                        r'^第[零一二三四五六七八九十百千万\d]+[章节回篇部页]',
                        r'^Chapter\\s*\\d+',
                        r'^Part\\s*\\d+',
                        r'^第\\d+[章节回篇部页]',
                        r'^[（\(]\s*\d+\s*[）\)]',          # (12) / （12） 括号章节（可带描述）
                        r'^\[\d+\]',                        # [12] 方括号章节（可带描述）
                        r'^\d+[\.、)\）]\s*\S',             # 12. / 12、 / 12) 带描述的章节
                        r'^[零一二三四五六七八九十]+、',
                        r'^[一二三四五六七八九十]+、',
                        r'^\\d+[\\.、\\s]+[^\\s]+',
                        r'^卷[一二三四五六七八九十百千万\\d]+',
                        r'^篇[一二三四五六七八九十百千万\\d]+',
                        r'^序\\s*[言章篇页]',
                        r'^前\\s*言',
                        r'^引\\s*言',
                        r'^楔\\s*子',
                        r'^尾声',
                        r'^后记',
                        r'^【.*】',
                        r'^\\[.*\\]',
                        r'^<.*>',
                    ]

                    import re

                    for line in paragraphs:
                        line = line.strip()
                        if not line:
                            continue

                        # 检查是否是Markdown标准标题
                        if line.startswith('###'):
                            # 三级标题
                            title = line.lstrip('#').strip()
                            html_content += f'<h3>{title}</h3>'
                        elif line.startswith('##'):
                            # 二级标题
                            title = line.lstrip('#').strip()
                            html_content += f'<h2>{title}</h2>'
                        elif line.startswith('#'):
                            # 一级标题
                            title = line.lstrip('#').strip()
                            html_content += f'<h1>{title}</h1>'
                        else:
                            # 检查是否是章节标题
                            is_chapter = False
                            for pattern in chapter_patterns:
                                if re.match(pattern, line, re.IGNORECASE):
                                    # 判断标题级别
                                    if re.match(r'^第[零一二三四五六七八九十百千万\d]+[章节回篇部页]', line) or re.match(r'^Chapter\\s*\\d+', line, re.IGNORECASE) or re.match(r'^卷[一二三四五六七八九十百千万\\d]+', line):
                                        html_content += f'<h1>{line}</h1>'
                                    elif re.match(r'^第\\d+[章节回篇部页]', line) or re.match(r'^Part\\s*\\d+', line, re.IGNORECASE) or re.match(r'^篇[一二三四五六七八九十百千万\\d]+', line):
                                        html_content += f'<h2>{line}</h2>'
                                    elif re.match(r'^[零一二三四五六七八九十]+、', line) or re.match(r'^[一二三四五六七八九十]+、', line):
                                        html_content += f'<h3>{line}</h3>'
                                    else:
                                        html_content += f'<h3>{line}</h3>'
                                    is_chapter = True
                                    break

                            if not is_chapter:
                                html_content += f'<p>{line}</p>'

                    # 如果没有识别到任何章节标题，尝试自动分段
                    if '<h1>' not in html_content and '<h2>' not in html_content and '<h3>' not in html_content:
                        # 统计段落数量
                        paragraph_count = html_content.count('<p>')
                        logger.info(f'未识别到章节标题，共有 {paragraph_count} 个段落')

                        # 如果段落数量大于20，尝试按照固定间隔添加章节标记
                        if paragraph_count > 20:
                            logger.info('段落数量较多，尝试自动分段')
                            paragraphs_with_chapters = html_content.split('<p>')
                            html_content_new = ''

                            # 每10个段落添加一个章节标题
                            chapter_num = 1
                            for i, para in enumerate(paragraphs_with_chapters):
                                if i == 0:
                                    continue  # 跳过第一个空段落

                                # 每10个段落添加章节标记
                                if (i - 1) % 10 == 0 and i > 1:
                                    html_content_new += f'<h3>章节 {chapter_num}</h3>'
                                    chapter_num += 1

                                if para:
                                    html_content_new += f'<p>{para}'

                            html_content = html_content_new

                    return html_content
                    
                else:
                    # 其他格式：直接返回，将换行转换为段落
                    lines = content.split('\n')
                    html_content = ''
                    for line in lines:
                        line = line.strip()
                        if line:
                            html_content += f'<p>{line}</p>'
                    return html_content
                    
        except UnicodeDecodeError:
            # 尝试其他编码
            try:
                with open(file_path, 'r', encoding='gbk') as f:
                    content = f.read()
                    paragraphs = content.split('\n')
                    html_content = ''
                    for para in paragraphs:
                        para = para.strip()
                        if para:
                            html_content += f'<p>{para}</p>'
                    return html_content
            except Exception:
                return f'<p>无法读取文件：{file_path}</p>'
        except Exception as e:
            return f'<p>读取文件时出错：{str(e)}</p>'
    
    @staticmethod
    def _build_offline_library(temp_dir: str, backend_url: str = "") -> str:
        """扫描已生成的离线阅读页，生成与网络版共用 UI 的离线书库首页。"""
        from urllib.parse import quote
        from src.utils.reader_web import build_portal_html

        by_key = {}
        for source in known_book_paths():
            key = book_key_for_path(source)
            if not key:
                continue
            by_key[key] = {
                "book_key": key,
                "book_id": Path(source).stem,
                "title": Path(source).stem,
                "author": "",
                "format": Path(source).suffix.lstrip(".").upper(),
                "tags": "",
                "pinyin": "",
                "reader_url": "",
            }
        try:
            names = os.listdir(temp_dir)
        except Exception:
            names = []
        for name in names:
            if not name.endswith("_reader.html"):
                continue
            key = name[:-len("_reader.html")]
            if not is_book_key(key):
                continue
            item = by_key.get(key) or {
                "book_key": key, "book_id": key, "title": key,
                "author": "", "format": "", "tags": "", "pinyin": "", "reader_url": "",
            }
            item["reader_url"] = Path(os.path.join(temp_dir, name)).as_uri() + "?book=" + quote(key, safe="")
            by_key[key] = item

        books = [item for item in by_key.values() if item.get("reader_url")]
        books.sort(key=lambda b: str(b.get("title") or ""))
        library_path = os.path.join(temp_dir, "br_offline_library.html")
        with open(library_path, "w", encoding="utf-8") as f:
            f.write(build_portal_html(offline_books=books, backend_url=backend_url))
        return Path(library_path).as_uri()

    @staticmethod
    def open_book_in_browser(file_path: str, theme: str = "light",
                          custom_settings: Optional[Dict[str, str]] = None,
                          pdf_password: Optional[str] = None,
                          on_progress_save: Optional[Callable[[float, int, int], None]] = None,
                          on_progress_load: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
                          on_annotations_save: Optional[Callable[[str, Dict[str, Any]], None]] = None,
                          on_annotations_load: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None):
        """
        在浏览器中打开书籍，支持进度同步
        
        Args:
            file_path: 书籍文件路径
            theme: 主题名称
            custom_settings: 自定义设置
            on_progress_save: 进度保存回调函数(progress, scrollTop, scrollHeight)
            on_progress_load: 进度加载回调函数，返回进度数据字典
            on_annotations_save: 标注保存回调(book_id, data)
            on_annotations_load: 标注加载回调(book_id)，返回 data 或 None
            
        Returns:
            (success: bool, message: str)
        """
        try:
            # 清理旧的服务器
            BrowserReader._cleanup_old_servers()

            # 检查文件是否存在
            if not os.path.exists(file_path):
                raise FileNotFoundError(f"文件不存在：{file_path}")

            # 获取书籍标题
            title = Path(file_path).stem
            
            # 读取文件内容
            content = BrowserReader.read_file_content(file_path, pdf_password=pdf_password)
            
            # 获取browser_server配置
            browser_server_host = "localhost"
            browser_server_port = 54321
            try:
                from src.config.config_manager import ConfigManager
                config_manager = ConfigManager.get_instance()
                config = config_manager.get_config()
                browser_server_config = config.get("browser_server", {})
                browser_server_host = browser_server_config.get("host", "localhost")
                browser_server_port = browser_server_config.get("port", 54321)
            except Exception as e:
                logger.warning(f"无法获取browser_server配置，使用默认值: {e}")
            # 故障转移扫描的起始端口（配置的基础端口）；实际端口可能因多实例顺延而不同
            browser_server_base_port = browser_server_port

            # 优先使用全局浏览器阅读器服务器
            save_url = None
            load_url = None
            server = None
            server_thread = None
            server_id = None
            
            try:
                from src.utils.browser_reader_server_manager import get_browser_reader_server_manager
                server_manager = get_browser_reader_server_manager()
                
                # 确保服务器正在运行
                if not server_manager.is_server_running():
                    logger.info("全局服务器未运行，尝试启动...")
                    server_started = server_manager.start_server()
                    if server_started:
                        logger.info("全局服务器启动成功")
                        # 等待一下确保服务器完全启动
                        time.sleep(0.5)
                    else:
                        logger.error("全局服务器启动失败")
                        # 启动失败，继续尝试启动独立服务器
                        pass
                else:
                    logger.info("全局服务器已在运行")
                
                # 获取服务器URL
                save_url, load_url = server_manager.get_server_urls()
                logger.info(f"获取到的服务器URL - save_url: {save_url}, load_url: {load_url}")
                logger.info(f"服务器状态 - running: {server_manager.is_server_running()}, server: {server_manager._server}")
                
                if save_url and load_url:
                    # 注册书籍特定的回调
                    if on_progress_save or on_progress_load or on_annotations_save or on_annotations_load:
                        # P6.11：与局域网 /reader 一致，进度回调键用书籍公开标识；
                        # 标注接口仍按页面 BOOK_ID(文件 stem) 上报，故单独按 stem 注册
                        if on_progress_save or on_progress_load:
                            server_manager.register_callbacks(
                                book_key_for_path(file_path), on_progress_save, on_progress_load)
                        if on_annotations_save or on_annotations_load:
                            server_manager.register_callbacks(
                                Path(file_path).stem,
                                on_annotations_save=on_annotations_save,
                                on_annotations_load=on_annotations_load)
                    
                    logger.info(f"使用全局浏览器阅读器服务器: {save_url}")
                else:
                    logger.warning("无法获取服务器URL，尝试启动独立服务器")
                    # 如果全局服务器不可用，启动独立服务器
                    save_url, load_url, server, server_thread = BrowserReader._start_progress_server(
                        file_path, on_progress_save, on_progress_load, on_annotations_save, on_annotations_load
                    )
                    if save_url and load_url:
                        # 保存服务器对象到全局字典，防止被垃圾回收
                        server_id = str(uuid.uuid4())
                        _active_servers[server_id] = {
                            'server': server,
                            'server_thread': server_thread,
                            'file_path': file_path,
                            'created_at': time.time()
                        }
                        logger.info(f"已启动独立服务器: {save_url}")
                
            except Exception as e:
                logger.error(f"获取或启动浏览器阅读器服务器失败: {e}", exc_info=True)
                # 最后的回退：尝试启动独立服务器
                try:
                    save_url, load_url, server, server_thread = BrowserReader._start_progress_server(
                        file_path, on_progress_save, on_progress_load, on_annotations_save, on_annotations_load
                    )
                    if save_url and load_url:
                        server_id = str(uuid.uuid4())
                        _active_servers[server_id] = {
                            'server': server,
                            'server_thread': server_thread,
                            'file_path': file_path,
                            'created_at': time.time()
                        }
                        logger.info(f"已启动备用服务器: {save_url}")
                except Exception as e2:
                    logger.error(f"启动备用服务器也失败: {e2}")
                    save_url = None
                    load_url = None
                # 保存服务器对象到全局字典，防止被垃圾回收
                server_id = str(uuid.uuid4())
                _active_servers[server_id] = {
                    'server': server,
                    'server_thread': server_thread,
                    'file_path': file_path,
                    'created_at': time.time()
                }
                logger.info(f"已保存服务器对象到全局字典，server_id={server_id}")
            
            # ★ 页面内的"期望服务地址"必须指向本实例实际使用的端口：
            # 多实例时每个实例独占一个端口，若仍注入配置里的基础端口，页面会去连别的实例。
            if save_url:
                try:
                    from urllib.parse import urlparse as _urlparse
                    _parsed_srv = _urlparse(save_url)
                    browser_server_host = _parsed_srv.hostname or browser_server_host
                    browser_server_port = _parsed_srv.port or browser_server_port
                    logger.info(f"阅读页注入服务地址: {browser_server_host}:{browser_server_port}")
                except Exception as _e:
                    logger.warning(f"解析阅读器服务地址失败，沿用配置端口: {_e}")

            # 获取书籍ID和初始进度
            book_id = Path(file_path).stem
            initial_progress = None
            initial_progress_ts = None
            
            # 如果有进度加载回调，尝试获取初始进度
            if on_progress_load:
                try:
                    progress_data = on_progress_load(book_id)
                    if progress_data and progress_data.get('progress') is not None:
                        initial_progress = float(progress_data['progress'])
                        initial_progress_ts = progress_timestamp_ms(progress_data)
                        logger.info(f"从Python端获取到初始进度: {initial_progress * 100:.2f}%")
                except Exception as e:
                    logger.warning(f"获取初始进度失败: {e}")
            
            # 读取浏览器阅读器锁屏开关与开屏密码（开屏密码由设置中心配置，离线页同样需要校验）
            try:
                from src.config.config_manager import ConfigManager
                _br_cfg = ConfigManager.get_instance().get_config().get("browser_server", {})
                _lock_enabled = bool(_br_cfg.get("lock_enabled", False))
                _startup_password_enabled = bool(_br_cfg.get("startup_password_enabled", False))
                _startup_password = str(_br_cfg.get("startup_password", "") or "")
            except Exception:
                _lock_enabled = False
                _startup_password_enabled = False
                _startup_password = ""

            # 计算后端数据接口地址（供浏览器阅读器连接；不可用时留空，仅本地模式）
            _api_base_url = ""
            try:
                from src.utils.browser_reader_server_manager import get_browser_reader_server_manager
                _api_base_url = get_browser_reader_server_manager().get_api_url() or ""
            except Exception:
                _api_base_url = ""
            # 后端接口密钥：直接读取配置，确保无论本地服务是否已启动都能正确注入到阅读页
            _api_secret = ""
            try:
                from src.config.config_manager import ConfigManager
                _api_secret = ConfigManager.get_instance().get_config().get("browser_server", {}).get("api_secret", "") or ""
            except Exception:
                _api_secret = ""

            # 公开书籍标识：同时用于页面内 book 操作与离线 HTML 文件名，避免暴露真实书名/目录
            book_key = book_key_for_path(file_path)
            temp_dir = tempfile.gettempdir()
            offline_library_url = Path(os.path.join(temp_dir, "br_offline_library.html")).as_uri()
            # 离线页访问网络书库时用 127.0.0.1，避免受局域网 IP 变化影响
            local_backend_url = f"http://127.0.0.1:{browser_server_port}"
            try:
                from urllib.parse import urlparse
                _actual_port = urlparse(save_url or "").port
                if _actual_port:
                    local_backend_url = f"http://127.0.0.1:{_actual_port}"
            except Exception:
                pass

            # 创建HTML
            html = BrowserReader.create_reader_html(
                content, title, theme, custom_settings, save_url, load_url,
                book_id, initial_progress, browser_server_host, browser_server_port,
                browser_server_base_port,
                file_path, lock_enabled=_lock_enabled, api_base_url=_api_base_url,
                api_secret=_api_secret,
                startup_password_enabled=_startup_password_enabled,
                startup_password=_startup_password,
                book_key=book_key,
                offline_library_url=offline_library_url,
                initial_progress_ts=initial_progress_ts
            )
            
            # 创建临时HTML文件：文件名只含公开书籍标识，不再是真实书名/路径派生名
            html_filename = f"{book_key}_reader.html"
            html_path = os.path.join(temp_dir, html_filename)

            # 注入「在浏览器中编辑」浮动按钮：启动本地编辑器服务并加入入口
            # （点击后跳转到浏览器编辑器，保存后可一键返回阅读页）
            try:
                from src.utils.browser_editor import get_editor_registry
                # P6.9：走进程级 LRU 池，最多 8 个编辑器实例；空闲 30 分钟自动关闭
                _editor_url = get_editor_registry().get_or_start(file_path, idle_timeout=1800)
                html = BrowserReader._inject_editor_button(html, _editor_url, "file://" + html_path)
            except Exception as _e:
                logger.warning(f"注入浏览器编辑按钮失败: {_e}")

            with open(html_path, 'w', encoding='utf-8') as f:
                f.write(html)

            # 重新生成离线书库首页（与网络版共用 build_portal_html），确保包含刚打开的这本书
            shell_url = ""
            try:
                BrowserReader._build_offline_library(temp_dir, local_backend_url)
                shell_url = offline_library_url
            except Exception as _lib_e:
                logger.warning(f"生成离线书库首页失败: {_lib_e}")

            # 统一入口：打开 App Shell，并通过路由参数直接进入阅读视图。
            # src 指向旧阅读页，在组件完全迁移前由 iframe 承载，保证功能不丢失。
            from urllib.parse import quote
            reader_file_url = Path(html_path).as_uri() + '?book=' + quote(book_key, safe='')
            if shell_url:
                # 同时携带 query 和 hash：兼容不同浏览器对 file:// URL 参数的处理差异。
                # 路由解析时 hash 优先，query 作为兜底，确保一定直接进入阅读视图。
                route = ('view=reader&book=' + quote(book_key, safe='') +
                         '&src=' + quote(reader_file_url, safe=''))
                open_url = shell_url + '?' + route + '#' + route
            else:
                open_url = reader_file_url

            # macOS 下 `open -a <browser> <url>` 会剥离 file:// URL 的 ?query 与 #hash，
            # 导致 App Shell 收不到 view=reader 路由参数、回退到书库页。
            # 借助一个无参数的本地启动页 + 页面内 location.replace 保留完整路由。
            launch_url = open_url
            if open_url.lower().startswith('file:') and ('?' in open_url or '#' in open_url):
                try:
                    import json as _json
                    launch_path = os.path.join(temp_dir, f'br_read_launch_{book_key}.html')
                    with open(launch_path, 'w', encoding='utf-8') as _lf:
                        _lf.write(
                            '<!DOCTYPE html><html><head><meta charset="utf-8">'
                            '<title>打开阅读器…</title></head><body>'
                            '<script>location.replace(' + _json.dumps(open_url) + ');</script>'
                            '</body></html>'
                        )
                    launch_url = Path(launch_path).as_uri()
                except Exception as _launch_e:
                    logger.warning(f"生成阅读启动页失败，回退直开: {_launch_e}")

            # 使用BrowserManager打开浏览器（macOS 走启动页，避免 file:// 路由参数被剥离）
            try:
                from src.utils.browser_manager import BrowserManager

                success = BrowserManager.open_url(launch_url)
                if success:
                    browser_name = BrowserManager.get_default_browser()
                    logger.info(f"使用 {browser_name} 浏览器打开书籍: {launch_url} -> {open_url}")
                else:
                    webbrowser.open(launch_url)
                    logger.warning(f"使用系统默认浏览器打开: {launch_url}")
            except Exception as e:
                webbrowser.open(launch_url)
                logger.warning(f"BrowserManager失败，使用系统默认浏览器打开: {e}")

            return True, f"已在浏览器中打开：{title}"

        except Exception as e:
            return False, f"打开书籍失败：{str(e)}"

    @staticmethod
    def _inject_editor_button(html: str, editor_url: str, return_url: str) -> str:
        """在阅读器 HTML 中注入「在浏览器中编辑」浮动按钮

        按钮位于左下角、锁屏按钮上方。点击后在**本页内**以浮层（iframe）
        打开本地浏览器编辑器，不新开窗口；编辑完成后在编辑器内点击
        「返回阅读 / 关闭」，编辑器会通过 postMessage 通知本页移除浮层，
        回到原阅读页（内容仍为打开时的快照，最新内容需重新打开本书）。
        """
        import json
        script = (
            '<script>'
            'window.__BR_EDITOR_URL__=' + json.dumps(editor_url) + ';'
            'window.__BR_RETURN_URL__=' + json.dumps(return_url) + ';'
            '(function(){'
            'var b=document.createElement("button");'
            'b.id="brEditFab";'
            'b.textContent="✎ 编辑";'
            'b.title="在浏览器中编辑本书";'
            'function openEditorOverlay(){'
            'if(document.getElementById("brEditorOverlay"))return;'
            'var base=window.__BR_EDITOR_URL__;'
            # P6.8：点击时按阅读页实际访问 host 重基，手机访问不再打开 127.0.0.1
            'try{var eu=new URL(base,location.href);'
            'if(location.hostname&&eu.hostname!==location.hostname){eu.hostname=location.hostname;}'
            'base=eu.toString();}catch(e){}'
            'var sep=base.indexOf("?")>=0?"&":"?";'
            'var u=base+sep+"return="+encodeURIComponent(window.__BR_RETURN_URL__||location.href);'
            'var ov=document.createElement("div");'
            'ov.id="brEditorOverlay";'
            'ov.style.cssText="position:fixed;inset:0;z-index:2147483646;background:#fff;";'
            'var ifr=document.createElement("iframe");'
            'ifr.src=u;'
            'ifr.style.cssText="width:100%;height:100%;border:none;";'
            'ov.appendChild(ifr);'
            'if(document.body)document.body.appendChild(ov);'
            '}'
            'window.__brOpenEditor=openEditorOverlay;'
            'b.onclick=openEditorOverlay;'
            'window.addEventListener("message",function(e){'
            'if(e&&e.data&&e.data.type==="br-editor-close"){'
            'var ov=document.getElementById("brEditorOverlay");'
            'if(ov)ov.remove();'
            '}'
            '});'
            'document.body.appendChild(b);'
            '})();'
            '</script>'
        )
        if "</body>" in html:
            return html.replace("</body>", script + "</body>", 1)
        return html + script

    @staticmethod
    def _start_progress_server(file_path: str,
                           on_progress_save: Optional[Callable[[float, int, int], None]],
                           on_progress_load: Optional[Callable[[], Optional[Dict[str, Any]]]],
                           on_annotations_save: Optional[Callable[[str, Dict[str, Any]], None]] = None,
                           on_annotations_load: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None):
        """
        启动进度同步服务器
        
        Args:
            file_path: 文件路径（用于标识书籍）
            on_progress_save: 进度保存回调
            on_progress_load: 进度加载回调
            on_annotations_save: 标注保存回调
            on_annotations_load: 标注加载回调
            
        Returns:
            (save_url, load_url, server, server_thread)
        """
        import random
        from src.config.config_manager import ConfigManager
        
        # 获取配置管理器
        config_manager = ConfigManager.get_instance()
        config = config_manager.get_config()
        browser_server_config = config.get("browser_server", {})

        # 密钥每次请求都读当前配置：留空即开放模式，设置中心改动后无需重启服务。
        # 延迟导入以避免循环依赖；_verify_request 与 BrowserReaderServerManager 同源
        from src.utils.browser_reader_server_manager import (
            _verify_request as _verify_func, get_runtime_secret
        )

        # 获取配置
        host = browser_server_config.get("host", "localhost")
        port = browser_server_config.get("port", 54321)
        port_range_min = browser_server_config.get("port_range_min", 10000)
        port_range_max = browser_server_config.get("port_range_max", 60000)
        max_retry = browser_server_config.get("max_retry_attempts", 10)
        enable_fixed_port = browser_server_config.get("enable_fixed_port", True)
        fixed_port = browser_server_config.get("fixed_port", 54321)
        
        # 确定最终端口
        if port == 0:
            # 端口为0时，随机分配端口
            final_port = random.randint(port_range_min, port_range_max)
            logger.info(f"端口设置为0，使用随机端口: {final_port}")
        else:
            final_port = port
            logger.info(f"使用指定端口: {final_port}")
        
        # 检测端口是否可用
        if enable_fixed_port and final_port == fixed_port:
            # 固定端口模式：端口被其它实例占用时顺延取一个可用端口（多实例各自独立，
            # 不能复用别人的服务，否则页面会连到别的实例的后端）
            if not BrowserReader._is_port_available(host, final_port):
                logger.warning(f"固定端口 {host}:{final_port} 被占用，顺延寻找可用端口")
                port = 0
                for candidate in range(final_port + 1, min(final_port + 100, int(port_range_max) + 1)):
                    if BrowserReader._is_port_available(host, candidate):
                        port = candidate
                        break
                if port == 0:
                    # 顺延窗口内无可用端口：按设置中心随机端口范围兜底（再失败才交由系统分配）
                    logger.info(f"顺延窗口内无可用端口，按随机端口范围 [{port_range_min}, {port_range_max}] 兜底")
                    for _ in range(max_retry):
                        cand = random.randint(int(port_range_min), int(port_range_max))
                        if BrowserReader._is_port_available(host, cand):
                            port = cand
                            break
                final_port = port
                logger.info(f"独立服务将使用端口: {final_port or '随机'}")
            else:
                logger.info(f"固定端口 {host}:{final_port} 可用")
                port = final_port
        else:
            # 非固定端口模式：检测端口是否可用，如果不可用则重试
            for attempt in range(max_retry):
                if BrowserReader._is_port_available(host, final_port):
                    logger.info(f"端口 {host}:{final_port} 可用")
                    port = final_port
                    break
                else:
                    logger.warning(f"端口 {host}:{final_port} 被占用，尝试其他端口")
                    if port == 0:
                        # 原本就是随机端口，继续随机
                        final_port = random.randint(port_range_min, port_range_max)
                    else:
                        # 指定端口被占用，也使用随机端口
                        final_port = random.randint(port_range_min, port_range_max)
            else:
                logger.error(f"经过 {max_retry} 次重试仍找不到可用端口")
                return None, None, None, None
        
        # 存储进度数据
        progress_data = {}
        
        # 创建请求处理器
        class ProgressHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass  # 禁用日志输出
            
            def do_GET(self):
                from urllib.parse import urlparse, parse_qs
                req_path = self.path.split('?')[0]
                parsed_q = parse_qs(urlparse(self.path).query)

                # 健康检查与静态翻译文件保持开放（只读、无用户数据）
                if req_path == '/health_check':
                    self.send_response(200)
                    self.send_header('Content-type', 'application/json')
                    apply_cors_headers(self)
                    self.end_headers()
                    try:
                        from src.utils.browser_reader_server_manager import get_process_instance_id
                        _inst = get_process_instance_id()
                    except Exception:
                        _inst = ""
                    self.wfile.write(json.dumps({"status": "ok", "instance": _inst}).encode())
                    return
                if req_path.startswith('/src/locales/'):
                    self.serve_static_file(self.path[1:])  # 移除开头的 /
                    return

                # 其余读取接口（进度/标注）均需密钥匹配；开放模式下 secret 为空则放行
                if not _verify_func(self.headers, parsed_q, get_runtime_secret()):
                    self.send_response(401)
                    self.send_header('Content-type', 'application/json')
                    apply_cors_headers(self)
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": "密钥无效或未提供"}).encode())
                    return

                if req_path == '/load_progress':
                    # 加载进度
                    if on_progress_load:
                        data = on_progress_load()
                        logger.info(f"从数据库加载进度数据: {data}")
                        if data:
                            self.send_response(200)
                            self.send_header('Content-type', 'application/json')
                            apply_cors_headers(self)
                            self.end_headers()
                            self.wfile.write(json.dumps(data).encode())
                        else:
                            self.send_response(404)
                            self.end_headers()
                elif req_path == '/load_annotations':
                    # 加载书籍标注（备用服务器，依赖回调）
                    book_id = parsed_q.get('book_id', [''])[0]
                    try:
                        data = on_annotations_load(book_id) if on_annotations_load else None
                    except Exception as _e:
                        logger.error(f"加载标注回调出错: {_e}")
                        data = None
                    if data is None:
                        data = {'highlights': [], 'notes': [], 'bookmarks': []}
                    self.send_response(200)
                    self.send_header('Content-type', 'application/json')
                    apply_cors_headers(self)
                    self.end_headers()
                    self.wfile.write(json.dumps({
                        "success": True,
                        "highlights": data.get("highlights", []),
                        "notes": data.get("notes", []),
                        "bookmarks": data.get("bookmarks", [])
                    }, ensure_ascii=False).encode('utf-8'))
                else:
                    self.send_response(404)
                    self.end_headers()
            
            def serve_static_file(self, relative_path):
                """提供静态文件访问"""
                try:
                    # 构建绝对路径
                    base_path = Path(__file__).parent.parent
                    file_path = base_path / relative_path
                    
                    if file_path.exists() and file_path.is_file():
                        # 读取文件内容
                        with open(file_path, 'r', encoding='utf-8') as f:
                            content = f.read()
                        
                        # 设置正确的Content-Type
                        if file_path.suffix == '.json':
                            content_type = 'application/json; charset=utf-8'
                        else:
                            content_type = 'text/plain; charset=utf-8'
                        
                        self.send_response(200)
                        self.send_header('Content-Type', content_type)
                        apply_cors_headers(self)
                        self.end_headers()
                        self.wfile.write(content.encode('utf-8'))
                    else:
                        self.send_response(404)
                        self.end_headers()
                except Exception as e:
                    logger.error(f"静态文件访问错误: {e}")
                    self.send_response(500)
                    self.end_headers()
            
            def do_POST(self):
                from urllib.parse import urlparse, parse_qs
                req_path = self.path.split('?')[0]
                parsed_q = parse_qs(urlparse(self.path).query)

                # 所有写接口均需密钥匹配；开放模式下 secret 为空则放行
                if not _verify_func(self.headers, parsed_q, get_runtime_secret()):
                    self.send_response(401)
                    self.send_header('Content-type', 'application/json')
                    apply_cors_headers(self)
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": "密钥无效或未提供"}).encode())
                    return

                if req_path == '/save_progress':
                    # 保存进度
                    content_length = int(self.headers['Content-Length'])
                    post_data = self.rfile.read(content_length)

                    try:
                        raw_json = post_data.decode('utf-8')
                        data = json.loads(raw_json)

                        progress_raw = data.get('progress', 0)
                        scroll_top = int(data.get('scrollTop', 0))
                        scroll_height = int(data.get('scrollHeight', 0))

                        logger.info(f"接收到保存进度请求:")
                        logger.info(f"  - 原始JSON字符串: {raw_json}")
                        logger.info(f"  - 解析后的data: {data}")
                        logger.info(f"  - progress原始值: {progress_raw}, 类型: {type(progress_raw)}")

                        # 转换为float
                        progress = float(progress_raw)
                        logger.info(f"  - progress转换后: {progress}, 类型: {type(progress)}")
                        logger.info(f"  - scrollTop: {scroll_top}px")
                        logger.info(f"  - scrollHeight: {scroll_height}px")

                        # 获取额外信息
                        current_page = int(data.get('current_page', 0))
                        total_pages = int(data.get('total_pages', 0))
                        word_count = int(data.get('word_count', 0))

                        logger.info(f"  - current_page: {current_page}, total_pages: {total_pages}, word_count: {word_count}")

                        if on_progress_save:
                            # P6.16：与统一服务一致，按本次请求 UA 绑定设备名供落库读取
                            from src.core.reading_progress_service import progress_device_scope
                            with progress_device_scope(self.headers.get('User-Agent', '')):
                                on_progress_save(progress, scroll_top, scroll_height,
                                                 current_page, total_pages, word_count)

                        self.send_response(200)
                        self.send_header('Content-type', 'application/json')
                        apply_cors_headers(self)
                        self.end_headers()
                        self.wfile.write(json.dumps({"status": "success"}).encode())
                    except Exception as e:
                        logger.error(f"保存进度出错: {e}")
                        self.send_response(500)
                        self.end_headers()
                elif req_path == '/translate':
                    # 翻译文本（复用系统翻译服务）
                    content_length = int(self.headers['Content-Length'])
                    post_data = self.rfile.read(content_length)
                    try:
                        data = json.loads(post_data.decode('utf-8'))
                        text = data.get('text', '')
                        target_lang = data.get('target_lang', 'zh')
                        source_lang = data.get('source_lang', 'auto')
                        from src.utils.browser_reader_server_manager import translate_text_via_manager
                        result = translate_text_via_manager(text, target_lang, source_lang)
                        self.send_response(200)
                        self.send_header('Content-type', 'application/json')
                        apply_cors_headers(self)
                        self.end_headers()
                        self.wfile.write(json.dumps(result, ensure_ascii=False).encode('utf-8'))
                    except Exception as e:
                        self.send_response(500)
                        self.send_header('Content-type', 'application/json')
                        apply_cors_headers(self)
                        self.end_headers()
                        self.wfile.write(json.dumps({"success": False, "error": str(e)}, ensure_ascii=False).encode('utf-8'))
                elif req_path == '/save_annotations':
                    # 保存书籍标注（备用服务器，依赖回调）
                    content_length = int(self.headers['Content-Length'])
                    post_data = self.rfile.read(content_length)
                    try:
                        data = json.loads(post_data.decode('utf-8'))
                        book_id = data.get('book_id', '')
                        if on_annotations_save:
                            on_annotations_save(book_id, {
                                'highlights': data.get('highlights', []),
                                'notes': data.get('notes', []),
                                'bookmarks': data.get('bookmarks', [])
                            })
                        self.send_response(200)
                        self.send_header('Content-type', 'application/json')
                        apply_cors_headers(self)
                        self.end_headers()
                        self.wfile.write(json.dumps({"success": True}, ensure_ascii=False).encode('utf-8'))
                    except Exception as e:
                        self.send_response(500)
                        self.send_header('Content-type', 'application/json')
                        apply_cors_headers(self)
                        self.end_headers()
                        self.wfile.write(json.dumps({"success": False, "error": str(e)}, ensure_ascii=False).encode('utf-8'))
                elif req_path == '/open_book_content':
                    # 备用服务器：浏览器阅读器后端解析二进制书籍（含加密PDF密码）
                    try:
                        clen = int(self.headers['Content-Length'])
                        _data = json.loads(self.rfile.read(clen).decode('utf-8'))
                        _path = (_data.get('path') or '').strip()
                        if not _path and _data.get('book'):
                            _path = resolve_path_by_book_key(_data['book'])
                        _pwd = _data.get('password') or None
                        result = BrowserReader.open_book_content_json(_path, _pwd)
                        self.send_response(200)
                        self.send_header('Content-type', 'application/json')
                        apply_cors_headers(self)
                        self.end_headers()
                        self.wfile.write(json.dumps(result, ensure_ascii=False).encode('utf-8'))
                    except Exception as e:
                        self.send_response(500)
                        self.send_header('Content-type', 'application/json')
                        apply_cors_headers(self)
                        self.end_headers()
                        self.wfile.write(json.dumps({"success": False, "error": str(e)}, ensure_ascii=False).encode('utf-8'))
                else:
                    self.send_response(404)
                    self.end_headers()
            
            def do_OPTIONS(self):
                # CORS预检请求：允许携带 X-Book-ID / X-API-Key 自定义头
                self.send_response(200)
                apply_cors_headers(self)
                self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
                self.send_header('Access-Control-Allow-Headers', 'Content-Type, X-Book-ID, X-API-Key')
                self.end_headers()
        
        # 启动服务器
        def try_start_server(port_to_try, server_host):
            """尝试在指定端口启动服务器"""
            try:
                server = HTTPServer((server_host, port_to_try), ProgressHandler)
                server_thread = Thread(target=server.serve_forever, daemon=True)
                server_thread.start()
                
                save_url = f"http://{server_host}:{port_to_try}/save_progress"
                load_url = f"http://{server_host}:{port_to_try}/load_progress"
                
                logger.info(f"浏览器阅读器服务器已启动: {server_host}:{port_to_try}")
                return save_url, load_url, server, server_thread
            except OSError as e:
                logger.warning(f"端口 {port_to_try} 启动失败: {e}")
                return None
        
        # 首先尝试初始端口
        result = try_start_server(port, host)
        if result:
            # 如果是固定端口且成功启动，保存配置
            if enable_fixed_port and fixed_port > 0 and port == fixed_port:
                logger.info(f"固定端口 {fixed_port} 启动成功")
            return result[0], result[1], result[2], result[3]
        
        # 如果固定端口启动失败，尝试其他端口
        if enable_fixed_port and fixed_port > 0 and port == fixed_port:
            logger.warning(f"固定端口 {fixed_port} 被占用，尝试其他端口")
            
            # 尝试端口范围内的随机端口
            for attempt in range(max_retry):
                fallback_port = random.randint(port_range_min, port_range_max)
                result = try_start_server(fallback_port, host)
                if result:
                    logger.info(f"使用备用端口 {fallback_port} 启动服务器")
                    return result[0], result[1], result[2], result[3]
            
            # 如果指定范围内都失败，扩大范围再尝试
            logger.warning("指定端口范围内都无可用的端口，扩大范围尝试")
            for attempt in range(5):
                fallback_port = random.randint(8000, 65000)
                result = try_start_server(fallback_port, host)
                if result:
                    logger.info(f"使用扩展范围端口 {fallback_port} 启动服务器")
                    return result[0], result[1], result[2], result[3]
        else:
            # 随机端口失败，继续尝试其他随机端口
            for attempt in range(max_retry - 1):
                fallback_port = random.randint(port_range_min, port_range_max)
                result = try_start_server(fallback_port, host)
                if result:
                    return result[0], result[1], result[2], result[3]
        
        # 所有尝试都失败
        logger.error("无法启动浏览器阅读器服务器，所有端口都被占用")
        return None, None, None, None

    @staticmethod
    def _is_port_available(host: str, port: int) -> bool:
        """
        检测端口是否可用
        
        Args:
            host: 主机地址
            port: 端口号
            
        Returns:
            bool: 端口是否可用
        """
        import socket

        # 用 bind 探测（与真正启动语义一致）；connect_ex 对"已监听但未 accept
        # 且 backlog 满"的端口会误判为空闲
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind((host, int(port)))
                return True
        except OSError:
            return False
        except Exception:
            return False
    
    @staticmethod
    def _resolve_host_address(host_config: str, custom_host: str) -> str:
        """
        解析主机地址
        
        Args:
            host_config: 主机配置值
            custom_host: 自定义主机地址
            
        Returns:
            str: 解析后的主机地址
        """
        if host_config == "custom" and custom_host:
            return custom_host.strip()
        elif host_config == "0.0.0.0":
            return "0.0.0.0"
        elif host_config == "127.0.0.1":
            return "127.0.0.1"
        else:
            return "localhost"
    
    @staticmethod
    def get_server_info() -> Dict[str, Any]:
        """
        获取浏览器阅读器服务器配置信息
        
        Returns:
            Dict[str, Any]: 服务器配置信息
        """
        from src.config.config_manager import ConfigManager
        
        config_manager = ConfigManager.get_instance()
        config = config_manager.get_config()
        browser_server_config = config.get("browser_server", {})
        
        return {
            "host": browser_server_config.get("host", "localhost"),
            "port": browser_server_config.get("port", 54321),
            "port_range_min": browser_server_config.get("port_range_min", 10000),
            "port_range_max": browser_server_config.get("port_range_max", 60000),
            "max_retry_attempts": browser_server_config.get("max_retry_attempts", 10),
        }
    
    @staticmethod
    def update_server_config(config: Dict[str, Any]) -> bool:
        """
        更新浏览器阅读器服务器配置
        
        Args:
            config: 新的配置字典
            
        Returns:
            bool: 更新是否成功
        """
        from src.config.config_manager import ConfigManager
        
        try:
            config_manager = ConfigManager.get_instance()
            full_config = config_manager.get_config()
            current_config = full_config.get("browser_server", {})
            
            # 合并配置
            current_config.update(config)
            full_config["browser_server"] = current_config
            config_manager.save_config(full_config)
            
            logger.info(f"浏览器服务器配置已更新: {config}")
            return True
        except Exception as e:
            logger.error(f"更新浏览器服务器配置失败: {e}")
            return False

    @staticmethod
    def _cleanup_old_servers(max_age_hours: int = 24) -> None:
        """
        清理旧的服务器对象，释放资源

        Args:
            max_age_hours: 服务器最大存活时间（小时）
        """
        try:
            current_time = time.time()
            max_age_seconds = max_age_hours * 3600

            # 找出所有过期的服务器
            expired_servers = [
                server_id for server_id, server_info in _active_servers.items()
                if current_time - server_info['created_at'] > max_age_seconds
            ]

            # 关闭并删除过期的服务器
            for server_id in expired_servers:
                try:
                    server_info = _active_servers[server_id]
                    server_info['server'].shutdown()
                    server_info['server'].server_close()
                    del _active_servers[server_id]
                    logger.info(f"已清理过期服务器: server_id={server_id}, file_path={server_info['file_path']}")
                except Exception as e:
                    logger.error(f"清理服务器失败: server_id={server_id}, error={e}")
                    del _active_servers[server_id]

            if expired_servers:
                logger.info(f"已清理 {len(expired_servers)} 个过期服务器，当前活跃服务器数: {len(_active_servers)}")
        except Exception as e:
            logger.error(f"清理服务器失败: {e}")