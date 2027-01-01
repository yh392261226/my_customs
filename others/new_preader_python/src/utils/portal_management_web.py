"""浏览器书库管理 UI 资源（N11.1–N11.6）。

独立模块注入统一 App Shell：书籍详情/预览/编辑/删除/编辑器、爬取管理、
书籍合并、补足缺失章节、章节搜索、卡片与文件列表视图切换。
全部交互只使用公开 book_key，HTTP 请求复用 BRAppRuntime 的密钥与后端地址。
"""

PORTAL_MGMT_CSS = r"""
/* --- N11 书库管理：顶部管理菜单 / 多选条 / 文件列表 / 弹窗 --- */
/* 防止 12 个既有按钮 + 管理菜单在窄桌面宽度下被 flex 压缩成竖排文字 */
.br-portal-hero-actions { flex-wrap: wrap; justify-content: flex-end; gap: 5px; }
.br-portal-hero-actions .br-portal-icon-btn { flex: 0 0 auto; white-space: nowrap; padding: 0 8px; gap: 5px; }
.br-portal-hero-actions .br-portal-icon-btn span { white-space: nowrap; }
.br-mgmt-wrap { position: relative; display: inline-flex; }
.br-mgmt-menu {
  display: none; position: fixed; z-index: 8000; min-width: 158px; padding: 6px;
  background: #fff; border: 1px solid #e3e5e9; border-radius: 10px;
  box-shadow: 0 12px 32px rgba(15, 23, 42, .14);
}
.br-mgmt-menu.show { display: block; }
.br-mgmt-menu button {
  display: block; width: 100%; text-align: left; border: none;
  background: transparent; padding: 8px 10px; border-radius: 6px;
  cursor: pointer; font-size: 13px; color: #24324a; white-space: nowrap;
}
.br-mgmt-menu button:hover { background: #eef5ff; color: #2f7cf6; }
.br-mgmt-menu button.active { color: #2f7cf6; font-weight: 600; }
.br-mgmt-btn.active { background: #2f7cf6; color: #fff; border-color: #2f7cf6; }
.br-mgmt-select-bar {
  display: none; align-items: center; gap: 10px; flex-wrap: wrap;
  padding: 9px 12px; margin: 8px 0; border-radius: 8px;
  background: #eef5ff; border: 1px solid #cfe0ff; font-size: 13px;
}
.br-mgmt-select-bar.show { display: flex; }
.br-mgmt-select-bar button {
  border: 1px solid #cfd6e2; background: #fff; color: #24324a;
  padding: 5px 11px; border-radius: 6px; cursor: pointer; font-size: 13px;
}
.br-mgmt-select-bar button:hover { border-color: #2f7cf6; color: #2f7cf6; }
.br-mgmt-select-bar .danger { color: #d93b3b; border-color: #f2c2c2; }
.br-mgmt-select-bar .danger:hover { color: #b71c1c; border-color: #d93b3b; }
.br-mgmt-selected-count { font-weight: 600; color: #1e56b3; }

/* 卡片内操作按钮组：与文件列表行操作保持同一套入口 */
.book-card.has-card-actions { min-height: 132px; }
.book-card.has-card-actions .book-meta { padding-bottom: 34px; }
.book-card .br-card-actions {
  position: absolute; right: 10px; bottom: 8px; left: 10px; z-index: 4;
  display: flex; gap: 8px; flex-wrap: nowrap; justify-content: flex-end;
}
.book-card .br-card-act {
  border: 1px solid #d0d5dd; background: rgba(255,255,255,.95);
  border-radius: 5px; padding: 3px 6px; font-size: 11px;
  cursor: pointer; color: #344054; white-space: nowrap;
}
.book-card .br-card-act:hover { border-color: #2f7cf6; color: #2f7cf6; }
.book-card .br-card-act.danger:hover { border-color: #d93b3b; color: #d93b3b; }
.br-mgmt-detected {
  margin-top: 8px; max-height: 130px; overflow: auto;
  border: 1px solid #eef0f3; border-radius: 6px;
}

/* 卡片多选复选框 */
.book-card .br-mgmt-check { display: none; }
.br-mgmt-active .book-card .br-mgmt-check {
  display: flex; align-items: center; gap: 4px; position: absolute;
  top: 8px; right: 8px; z-index: 5; padding: 2px 5px;
  background: rgba(255,255,255,.94); border: 1px solid #d5dce8;
  border-radius: 5px; font-size: 11px; cursor: pointer;
}
.br-mgmt-active .book-card.selected { outline: 2px solid #2f7cf6; }

/* 文件列表形式：对齐 FileManager 企业版「操作日志」表格的紧凑行风格 */
.br-file-list {
  display: none; margin-top: 12px; border: 1px solid #e3e5e9;
  border-radius: 8px; background: #fff; overflow: hidden;
}
.br-file-list.show { display: block; overflow-x: auto; }
.br-file-row {
  display: grid; grid-template-columns: 200px minmax(64px, 0.8fr)
    48px 70px 130px 58px 108px 268px;
  align-items: center; gap: 6px; padding: 9px 12px; font-size: 13px;
  border-bottom: 1px solid #eef0f3; min-height: 42px;
}
.br-file-row:last-child { border-bottom: none; }
.br-file-row.head {
  background: #f7f8fa; color: #667085; font-weight: 600; font-size: 12px;
  border-bottom: 1px solid #e3e5e9;
}
.br-file-row.head .br-file-cell[data-sort] { cursor: pointer; user-select: none; }
.br-file-row.head .br-file-cell[data-sort]:hover { color: #2f7cf6; }
.br-file-row.head .br-file-cell[data-sort-dir] { color: #1e56b3; }
.br-file-row.data:hover { background: #f5f9ff; cursor: pointer; }
.br-file-row.data.selected { background: #e8f2ff; }
.br-file-cell { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.br-file-cell.title, .br-file-cell.cats {
  white-space: normal; overflow: visible; text-overflow: clip;
  overflow-wrap: anywhere; word-break: break-word;
  align-self: start; line-height: 1.45;
}
.br-file-cell.title { font-weight: 600; color: #1f2937; }
.br-file-cell.muted { color: #667085; }
.br-file-row .br-file-actions { display: flex; gap: 8px; justify-content: flex-end; }
.br-file-row .br-file-actions button {
  border: 1px solid #e3e5e9; background: #fff; border-radius: 5px;
  padding: 3px 6px; font-size: 11px; cursor: pointer; color: #344054;
}
.br-file-row .br-file-actions button:hover { border-color: #2f7cf6; color: #2f7cf6; }
.br-file-row .br-file-actions button.danger:hover { border-color: #d93b3b; color: #d93b3b; }
.br-file-row .br-mgmt-check { display: none; }
.br-mgmt-active .br-file-row .br-mgmt-check { display: inline-flex; align-items: center; gap: 3px; }

/* 弹窗 */
.br-mgmt-overlay {
  position: fixed; inset: 0; z-index: 9000; display: none;
  background: rgba(15, 23, 42, .42); align-items: center; justify-content: center;
  padding: 18px;
}
.br-mgmt-overlay.show { display: flex; }
.br-mgmt-dialog {
  width: min(780px, 96vw); max-height: 86vh; display: flex;
  flex-direction: column; background: #fff; border-radius: 12px;
  box-shadow: 0 20px 60px rgba(15,23,42,.22); overflow: hidden;
}
.br-mgmt-head {
  display: flex; align-items: center; justify-content: space-between;
  padding: 14px 18px; border-bottom: 1px solid #eef0f3; font-weight: 600; font-size: 15px;
}
.br-mgmt-head button {
  border: none; background: transparent; font-size: 20px; cursor: pointer; color: #667085;
}
.br-mgmt-body { padding: 16px 18px; overflow: auto; font-size: 13px; line-height: 1.6; }
.br-mgmt-foot {
  padding: 10px 18px; border-top: 1px solid #eef0f3; display: flex;
  justify-content: flex-end; gap: 8px; background: #fafbfc;
}
.br-mgmt-foot button {
  border: 1px solid #d0d5dd; background: #fff; border-radius: 6px;
  padding: 6px 14px; cursor: pointer; font-size: 13px;
}
.br-mgmt-foot button.primary { background: #2f7cf6; color: #fff; border-color: #2f7cf6; }
.br-mgmt-body h4 { margin: 14px 0 6px; font-size: 13px; color: #344054; }
.br-mgmt-body label { display: block; margin: 8px 0 4px; color: #475467; font-weight: 600; }
.br-mgmt-body input[type="text"], .br-mgmt-body input[type="search"],
.br-mgmt-body textarea, .br-mgmt-body select {
  width: 100%; border: 1px solid #d0d5dd; border-radius: 6px;
  padding: 7px 9px; font-size: 13px; box-sizing: border-box; background: #fff;
}
.br-mgmt-body textarea { min-height: 76px; resize: vertical; }
.br-mgmt-kv { display: grid; grid-template-columns: 96px 1fr; gap: 6px 10px; margin: 8px 0; }
.br-mgmt-kv .k { color: #667085; }
.br-mgmt-kv .v { color: #1f2937; word-break: break-all; }
.br-mgmt-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 14px; }
.br-mgmt-actions button {
  border: 1px solid #d0d5dd; background: #fff; border-radius: 6px;
  padding: 6px 12px; cursor: pointer; font-size: 13px;
}
.br-mgmt-actions button:hover { border-color: #2f7cf6; color: #2f7cf6; }
.br-mgmt-actions button.danger { color: #d93b3b; border-color: #f2c2c2; }
.br-mgmt-preview-text {
  white-space: pre-wrap; background: #f8f9fb; border: 1px solid #eef0f3;
  border-radius: 6px; padding: 10px 12px; max-height: 260px; overflow: auto;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px;
}
.br-mgmt-list {
  border: 1px solid #eef0f3; border-radius: 6px; max-height: 220px;
  overflow: auto; margin-top: 6px;
}
.br-mgmt-list-item {
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  padding: 6px 10px; border-bottom: 1px solid #f2f4f7; font-size: 12px;
}
.br-mgmt-list-item:last-child { border-bottom: none; }
.br-mgmt-list-item span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.br-mgmt-list-item button {
  border: 1px solid #d0d5dd; background: #fff; border-radius: 4px;
  padding: 2px 7px; cursor: pointer; font-size: 11px; flex: none;
}
.br-mgmt-tip { color: #1e56b3; background: #eef5ff; border-radius: 6px; padding: 7px 10px; margin: 8px 0; }
.br-mgmt-err { color: #b42318; background: #fef3f2; border-radius: 6px; padding: 7px 10px; margin: 8px 0; }
.br-mgmt-inline { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.br-mgmt-inline input, .br-mgmt-inline select { flex: 1; min-width: 120px; width: auto !important; }
@media (max-width: 768px) {
  /* 手机端也显示文件列表：表头与行横向滚动对齐，保留表头排序与行内操作 */
  .br-file-list.show { -webkit-overflow-scrolling: touch; }
  .br-file-row {
    width: max-content; min-width: 100%; font-size: 12px; padding: 8px 10px; gap: 10px;
    grid-template-columns: 150px minmax(75px, 1fr) 50px 72px 100px 60px 108px 284px;
  }
  .br-file-row .br-file-actions { gap: 10px; }
  .br-file-row .br-file-actions button { padding: 4px 7px; font-size: 12px; }
  /* 手机端按钮触控高度 44px，给卡片底部留足空间避免压到 chips */
  .book-card.has-card-actions { min-height: 184px; }
  .book-card.has-card-actions .book-meta { padding-bottom: 60px; }
  .br-mgmt-select-bar { gap: 6px; padding: 8px; font-size: 12px; }
  .br-mgmt-select-bar button { padding: 5px 8px; font-size: 12px; }
  .br-mgmt-overlay { padding: 8px; }
  .br-mgmt-dialog { width: 100%; max-height: 92vh; }
  .br-mgmt-body { padding: 12px; }
}
"""

PORTAL_MGMT_HTML = r"""
<div class="br-mgmt-select-bar" id="brMgmtSelectBar">
  <label><input type="checkbox" id="brMgmtSelectAll"> __PORTAL_SELECT_ALL__</label>
  <span class="br-mgmt-selected-count" id="brMgmtSelectedCount">已选 0 本</span>
  <button type="button" id="brMgmtDoMerge">合并选中</button>
  <button type="button" id="brMgmtDoFill">补足缺失章节</button>
  <button type="button" id="brMgmtDoDelete" class="danger">删除选中</button>
  <button type="button" id="brMgmtSelectExit">退出多选</button>
</div>
<div class="br-file-list" id="brFileList">
  <div class="br-file-row head">
    <div class="br-file-cell" data-sort="title">书名</div>
    <div class="br-file-cell" data-sort="author">作者</div>
    <div class="br-file-cell" data-sort="format">格式</div>
    <div class="br-file-cell" data-sort="size">大小</div>
    <div class="br-file-cell" data-sort="tags">分类 / 标签</div>
    <div class="br-file-cell" data-sort="progress">进度</div>
    <div class="br-file-cell" data-sort="add_date">添加时间</div>
    <div class="br-file-cell" style="text-align:right">操作</div>
  </div>
  <div id="brFileRows"></div>
</div>
<div class="br-mgmt-overlay" id="brMgmtModal" role="dialog" aria-modal="true">
  <div class="br-mgmt-dialog">
    <div class="br-mgmt-head"><span id="brMgmtTitle">书籍管理</span>
      <button type="button" id="brMgmtClose" aria-label="关闭">&times;</button>
    </div>
    <div class="br-mgmt-body" id="brMgmtBody"></div>
    <div class="br-mgmt-foot" id="brMgmtFoot" style="display:none"></div>
  </div>
</div>
"""

PORTAL_MGMT_JS = r"""
(function () {
  'use strict';
  var VIEW_KEY = 'brPortalViewMode';
  var MGMT_BTN = '<button type="button" class="br-portal-icon-btn br-mgmt-btn" ';
  var selected = {};
  var mgmtMode = false;
  var lastItems = [];
  var currentBooks = [];
  var toastTimer = null;
  var tabMonitorTimer = null;
  var modalCleanup = null;

  function $(id) { return document.getElementById(id); }
  function safe(fn) { try { return fn(); } catch (e) { return null; } }
  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function rt() { return window.BRAppRuntime; }
  function apiUrl(path) { return rt().withKey(rt().apiUrl(path)); }
  function apiJson(path, opts) {
    var o = opts || {};
    var headers = Object.assign({}, rt().apiHeaders() || {}, o.headers || {});
    if (o.body && typeof o.body === 'object' && !(o.body instanceof Blob)) {
      headers['Content-Type'] = 'application/json';
      o.body = JSON.stringify(o.body);
    }
    o.headers = headers;
    o.cache = 'no-store';
    return fetch(apiUrl(path), o).then(function (r) {
      return r.json().then(function (d) {
        if (!r.ok || d && d.success === false) {
          throw new Error((d && (d.error || d.message)) || ('HTTP ' + r.status));
        }
        return d;
      });
    });
  }
  function tip(text) {
    var el = $('tip');
    if (el) { el.textContent = text || ''; }
  }
  function say(text) {
    tip(text);
    if (!toastTimer) {
      var box = document.createElement('div');
      box.className = 'br-mgmt-tip';
      box.style.cssText = 'position:fixed;right:18px;bottom:64px;z-index:9500;max-width:360px;';
      box.textContent = text;
      document.body.appendChild(box);
      setTimeout(function () { if (box.parentNode) box.parentNode.removeChild(box); }, 3200);
    }
  }
  function isMobile() { return window.innerWidth <= 768; }
  function viewMode() {
    /* 手机端同样默认文件列表；用户可切回卡片，选择记入 localStorage */
    return safe(function () { return localStorage.getItem(VIEW_KEY); }) || (isMobile() ? 'file' : 'card');
  }
  function setViewMode(mode) {
    safe(function () { localStorage.setItem(VIEW_KEY, mode); });
    applyViewMode();
    if (window.BRPortalMgmt) { window.BRPortalMgmt.afterRender(lastItems); }
  }
  function applyViewMode() {
    var mode = viewMode();
    var list = $('brFileList');
    var grid = $('bookGrid');
    var btn = $('brViewToggleBtn');
    var showFile = mode === 'file';
    if (list) { list.classList.toggle('show', showFile); }
    if (grid) { grid.style.display = showFile ? 'none' : ''; }
    if (btn) { btn.textContent = showFile ? '卡片视图' : '文件列表'; }
  }
  function fmtSize(n) {
    n = Number(n || 0);
    if (n < 1024) { return (n || 0) + ' B'; }
    if (n < 1024 * 1024) { return (n / 1024).toFixed(1) + ' KB'; }
    return (n / (1024 * 1024)).toFixed(1) + ' MB';
  }
  function fmtDate(s) { return s ? String(s).slice(0, 16).replace('T', ' ') : '—'; }

  /* ---------- 弹窗 ---------- */
  function openModal(title, bodyNode) {
    var overlay = $('brMgmtModal'), body = $('brMgmtBody'), head = $('brMgmtTitle');
    if (!overlay || !body) { return; }
    head.textContent = title || '书籍管理';
    body.innerHTML = '';
    if (typeof bodyNode === 'string') { body.innerHTML = bodyNode; }
    else if (bodyNode) { body.appendChild(bodyNode); }
    $('brMgmtFoot').style.display = 'none';
    overlay.classList.add('show');
  }
  function closeModal() {
    var overlay = $('brMgmtModal');
    if (overlay) { overlay.classList.remove('show'); }
    if (typeof modalCleanup === 'function') {
      var fn = modalCleanup; modalCleanup = null; fn();
    }
  }
  function showErr(msg) {
    var body = $('brMgmtBody');
    if (!body) { return; }
    var div = document.createElement('div');
    div.className = 'br-mgmt-err';
    div.textContent = msg || '操作失败';
    body.insertBefore(div, body.firstChild);
  }
  function confirmDelete(keys) {
    var list = (keys || []).filter(Boolean);
    if (!list.length) { say('请先选择书籍'); return; }
    var names = currentBooks.filter(function (b) { return list.indexOf(b.book_key) >= 0; })
      .map(function (b) { return b.title || b.book_key; }).slice(0, 5);
    var html = '<h4>删除网络书库中的书籍</h4>' +
      '<div>确定删除以下 ' + list.length + ' 本书？删除会进入回收站，可在桌面端撤销。</div>' +
      '<div class="br-mgmt-list">' + names.map(function (n) {
        return '<div class="br-mgmt-list-item"><span>' + esc(n) + '</span></div>';
      }).join('') + '</div>' +
      '<label style="margin-top:10px"><input type="checkbox" id="brMgmtDelFile"> 同时把物理文件移入回收站（默认只删记录）</label>' +
      '<div class="br-mgmt-actions"><button type="button" id="brMgmtDelOk" class="danger">确认删除</button>' +
      '<button type="button" id="brMgmtDelCancel">取消</button></div>';
    openModal('删除书籍', html);
    $('brMgmtDelCancel').onclick = closeModal;
    $('brMgmtDelOk').onclick = function () {
      var delFile = !!($('brMgmtDelFile') && $('brMgmtDelFile').checked);
      var chain = Promise.resolve();
      var done = 0;
      list.forEach(function (k) {
        chain = chain.then(function () {
          return apiJson('/api/portal/books/' + encodeURIComponent(k) +
            (delFile ? '?delete_file=1' : ''), { method: 'DELETE' });
        }).then(function () { done++; }).catch(function () {});
      });
      chain.then(function () {
        list.forEach(function (k) { delete selected[k]; });
        closeModal();
        say('已删除 ' + done + '/' + list.length + ' 本');
        if (window.BRPortalMgmt) { window.BRPortalMgmt.refresh(); }
      });
    };
  }

  /* ---------- 详情 / 预览 / 编辑 / 编辑器 ---------- */
  function showDetail(key) {
    apiJson('/api/portal/books/' + encodeURIComponent(key)).then(function (d) {
      var b = d.item || {};
      var kv = [
        ['书名', b.title], ['作者', b.author], ['格式', b.format],
        ['大小', fmtSize(b.file_size)], ['分类', b.categories], ['标签', b.tags],
        ['丛书', b.series], ['阅读状态', b.reading_status], ['章节数', b.chapter_count],
        ['加入时间', fmtDate(b.add_date)], ['文件状态', b.file_exists ? '存在' : '缺失']
      ];
      var html = '<div class="br-mgmt-kv">' + kv.map(function (p) {
        return '<div class="k">' + esc(p[0]) + '</div><div class="v">' + esc(p[1] || '—') + '</div>';
      }).join('') + '</div>' +
        '<div class="br-mgmt-actions">' +
        '<button type="button" id="brMgmtActPreview">预览正文</button>' +
        '<button type="button" id="brMgmtActEdit">修改信息</button>' +
        '<button type="button" id="brMgmtActEditor">用编辑器编辑</button>' +
        '<button type="button" id="brMgmtActRead">阅读</button>' +
        '<button type="button" id="brMgmtActDelete" class="danger">删除</button>' +
        '</div>';
      openModal('书籍详情', html);
      $('brMgmtActPreview').onclick = function () { showPreview(key); };
      $('brMgmtActEdit').onclick = function () { showEdit(key); };
      $('brMgmtActEditor').onclick = function () { openEditor(key); };
      $('brMgmtActRead').onclick = function () {
        closeModal();
        if (window.BRAppRouter) { window.BRAppRouter.showReader(key, '', true, b.title || ''); }
      };
      $('brMgmtActDelete').onclick = function () { confirmDelete([key]); };
    }).catch(function (e) { openModal('书籍详情', ''); showErr(e.message); });
  }

  function showPreview(key) {
    openModal('书籍预览', '<div class="br-mgmt-tip">正在载入预览…</div>');
    apiJson('/api/portal/books/' + encodeURIComponent(key) + '/preview?chars=4000').then(function (d) {
      var html = '<div class="br-mgmt-inline"><input type="search" id="brMgmtChapQ" placeholder="搜索章节标题">' +
        '<button type="button" id="brMgmtChapSearch">搜索章节</button>' +
        '<button type="button" id="brMgmtChapClear">全部章节</button></div>' +
        '<div class="br-mgmt-list" id="brMgmtChapList"></div>' +
        '<h4>正文预览' + (d.truncated ? '（仅前 4000 字）' : '') + '</h4>' +
        '<div class="br-mgmt-preview-text">' + esc(d.preview || '') + '</div>';
      openModal('书籍预览', html);
      function renderChaps(items) {
        var box = $('brMgmtChapList');
        box.innerHTML = '';
        (items || []).forEach(function (c) {
          var row = document.createElement('div');
          row.className = 'br-mgmt-list-item';
          var s = document.createElement('span');
          s.textContent = (c.index + 1) + '. ' + (c.title || '未命名章节');
          var btn = document.createElement('button');
          btn.textContent = '定位';
          btn.onclick = function () {
            closeModal();
            if (window.BRAppRouter) { window.BRAppRouter.showReader(key, '', true, d.title || ''); }
            setTimeout(function () {
              if (window.BRAppRouter) { window.BRAppRouter.sendReaderAction('toc-jump', String(c.index)); }
            }, 700);
          };
          row.appendChild(s); row.appendChild(btn); box.appendChild(row);
        });
        if (!(items || []).length) { box.innerHTML = '<div class="br-mgmt-list-item">未找到匹配章节</div>'; }
      }
      renderChaps(d.chapters || []);
      $('brMgmtChapSearch').onclick = function () {
        var q = $('brMgmtChapQ').value.trim();
        apiJson('/api/portal/books/' + encodeURIComponent(key) + '/chapters?q=' + encodeURIComponent(q))
          .then(function (r) { renderChaps(r.items); }).catch(function (e) { showErr(e.message); });
      };
      $('brMgmtChapQ').onkeydown = function (e) {
        if (e.key === 'Enter') { $('brMgmtChapSearch').click(); }
      };
      $('brMgmtChapClear').onclick = function () { renderChaps(d.chapters || []); };
    }).catch(function (e) { openModal('书籍预览', ''); showErr(e.message); });
  }

  function showEdit(key) {
    apiJson('/api/portal/books/' + encodeURIComponent(key)).then(function (d) {
      var b = d.item || {};
      var fields = [['title', '书名'], ['author', '作者'], ['tags', '标签'],
                    ['categories', '分类'], ['series', '丛书'], ['reading_status', '阅读状态']];
      var html = fields.map(function (f) {
        return '<label>' + f[1] + '</label><input type="text" id="brEdit_' + f[0] +
          '" value="' + esc(b[f[0]] || '') + '">';
      }).join('') +
        '<div class="br-mgmt-actions"><button type="button" id="brMgmtEditSave">保存修改</button>' +
        '<button type="button" id="brMgmtEditCancel">取消</button></div>';
      openModal('修改书籍信息', html);
      $('brMgmtEditCancel').onclick = closeModal;
      $('brMgmtEditSave').onclick = function () {
        var patch = {};
        fields.forEach(function (f) { patch[f[0]] = $('brEdit_' + f[0]).value.trim(); });
        apiJson('/api/portal/books/' + encodeURIComponent(key), { method: 'PUT', body: patch })
          .then(function () {
            closeModal(); say('书籍信息已保存');
            if (window.BRPortalMgmt) { window.BRPortalMgmt.refresh(); }
          }).catch(function (e) { showErr(e.message); });
      };
    }).catch(function (e) { openModal('修改书籍信息', ''); showErr(e.message); });
  }

  function openEditor(key) {
    say('正在打开浏览器编辑器…');
    apiJson('/api/portal/books/' + encodeURIComponent(key) + '/editor', { method: 'POST' })
      .then(function (d) {
        if (!d.url) { throw new Error(d.error || '编辑器地址不可用'); }
        window.open(d.url, '_blank', 'noopener');
        say('编辑器已打开');
      }).catch(function (e) { say('编辑器打开失败：' + e.message); });
  }

  /* ---------- 爬取管理 ---------- */
  function showCrawlManager() {
    openModal('爬取管理', '<div class="br-mgmt-tip">正在载入站点与爬取历史…</div>');
    Promise.all([apiJson('/api/portal/crawl/sites'), apiJson('/api/portal/crawl/history?limit=20')])
      .then(function (res) {
        var sites = (res[0].items || []).filter(function (s) { return s.status === '正常'; });
        var hist = res[1].items || [];
        var opts = sites.map(function (s) {
          return '<option value="' + esc(s.id) + '">' + esc(s.name) + '</option>';
        }).join('');
        var html = '<h4>监听浏览器标签获取书籍 ID</h4>' +
          '<label>监听浏览器</label><select id="brCrawlBrowser">' +
          '<option value="chrome">Google Chrome</option>' +
          '<option value="safari">Safari</option>' +
          '<option value="brave">Brave Browser</option></select>' +
          '<div class="br-mgmt-inline"><button type="button" id="brCrawlMonitorStart">开始监听标签</button>' +
          '<button type="button" id="brCrawlMonitorStop" disabled>停止监听</button>' +
          '<span id="brCrawlMonitorState" style="color:#667085">未监听</span></div>' +
          '<div class="br-mgmt-detected" id="brCrawlDetected"><div class="br-mgmt-list-item">开始监听后，Python 端会自动读取已配置网站的标签页，取得书籍 ID 并关闭该标签</div></div>' +
          '<h4>新增书籍（提交爬取任务）</h4>' +
          '<label>选择网站</label><select id="brCrawlSite">' + opts + '</select>' +
          '<label>小说 ID（多个用英文逗号或换行分隔，监听到的 ID 会自动追加）</label>' +
          '<textarea id="brCrawlIds" placeholder="例如：12345, 67890"></textarea>' +
          '<div class="br-mgmt-actions"><button type="button" id="brCrawlSubmit">开始爬取</button>' +
          '<button type="button" id="brCrawlRefresh">刷新历史</button></div>' +
          '<div id="brCrawlStatus"></div>' +
          '<h4>最近爬取历史</h4><div class="br-mgmt-list" id="brCrawlHist"></div>';
        openModal('爬取管理', html);
        function renderHist(items) {
          var box = $('brCrawlHist');
          box.innerHTML = '';
          (items || []).forEach(function (h) {
            var row = document.createElement('div');
            row.className = 'br-mgmt-list-item';
            var s = document.createElement('span');
            s.textContent = fmtDate(h.crawl_time) + ' · ' + (h.novel_title || h.novel_id || '') +
              ' · ' + (h.status || '') + (h.error_message ? ' · ' + h.error_message : '');
            s.title = s.textContent;
            row.appendChild(s);
            if (h.book_key) {
              var b = document.createElement('button');
              b.textContent = '详情';
              b.onclick = function () { showDetail(h.book_key); };
              row.appendChild(b);
            }
            box.appendChild(row);
          });
          if (!(items || []).length) { box.innerHTML = '<div class="br-mgmt-list-item">暂无爬取记录</div>'; }
        }
        renderHist(hist);
        var siteOpts = {};
        sites.forEach(function (s) { siteOpts[String(s.id)] = s; });
        function appendDetected(items) {
          if (!(items || []).length) { return; }
          var box = $('brCrawlDetected');
          if (box && box.getAttribute('data-empty') === '1') { box.innerHTML = ''; box.removeAttribute('data-empty'); }
          var ta = $('brCrawlIds');
          (items || []).forEach(function (d) {
            var ids = (ta ? ta.value : '').split(/[\s,，;；]+/).filter(Boolean);
            if (ids.indexOf(String(d.novel_id)) < 0) {
              if (ta) { ta.value = (ta.value.trim() ? ta.value.trim() + ', ' : '') + d.novel_id; }
            }
            if (siteOpts[String(d.site_id)] && $('brCrawlSite')) {
              $('brCrawlSite').value = String(d.site_id);
            }
            var row = document.createElement('div');
            row.className = 'br-mgmt-list-item';
            row.setAttribute('data-novel-id', String(d.novel_id));
            var s = document.createElement('span');
            s.textContent = (d.site_name || '网站') + ' · ' + d.novel_id +
              (d.title ? ' · ' + d.title : '') +
              (d.tab_closed === true ? ' · 已关闭标签' :
                (d.close_error ? ' · 关闭标签失败：' + d.close_error : ' · 标签未关闭'));
            s.title = d.url || s.textContent;
            row.appendChild(s);
            if (box) { box.insertBefore(row, box.firstChild); }
          });
        }
        function syncMonitorUi(on, text) {
          var st = $('brCrawlMonitorState');
          if (st) { st.textContent = text || (on ? '监听中' : '未监听'); }
          var bStart = $('brCrawlMonitorStart'), bStop = $('brCrawlMonitorStop');
          if (bStart) { bStart.disabled = !!on; }
          if (bStop) { bStop.disabled = !on; }
          var sel = $('brCrawlBrowser'); if (sel) { sel.disabled = !!on; }
        }
        function stopMonitor() {
          if (tabMonitorTimer) { clearInterval(tabMonitorTimer); tabMonitorTimer = null; }
          syncMonitorUi(false);
          apiJson('/api/portal/crawl/monitor/stop', { method: 'POST', body: {} }).catch(function () {});
        }
        modalCleanup = stopMonitor;
        var detectedBox = $('brCrawlDetected');
        if (detectedBox) { detectedBox.setAttribute('data-empty', '1'); }
        $('brCrawlMonitorStart').onclick = function () {
          var browserType = $('brCrawlBrowser') ? $('brCrawlBrowser').value : 'chrome';
          syncMonitorUi(false, '正在启动监听…');
          apiJson('/api/portal/crawl/monitor/start', {
            method: 'POST', body: { interval: 5, browser_type: browserType }
          }).then(function () {
            syncMonitorUi(true, '监听中（取得书籍 ID 后自动关闭对应标签）');
            if (tabMonitorTimer) { clearInterval(tabMonitorTimer); }
            tabMonitorTimer = setInterval(function () {
              apiJson('/api/portal/crawl/monitor/poll').then(function (d) {
                appendDetected(d.detected);
                if (!d.monitoring) { clearInterval(tabMonitorTimer); tabMonitorTimer = null; syncMonitorUi(false); }
              }).catch(function () {});
            }, 2000);
          }).catch(function (e) {
            syncMonitorUi(false, '监听启动失败：' + e.message);
          });
        };
        $('brCrawlMonitorStop').onclick = stopMonitor;
        $('brCrawlRefresh').onclick = function () {
          apiJson('/api/portal/crawl/history?limit=20')
            .then(function (d) { renderHist(d.items); }).catch(function (e) { showErr(e.message); });
        };
        $('brCrawlSubmit').onclick = function () {
          var siteId = Number($('brCrawlSite').value);
          var raw = ($('brCrawlIds').value || '').trim();
          var ids = raw.split(/[\s,，;；]+/).filter(Boolean);
          if (!siteId || !ids.length) { showErr('请选择网站并填写小说 ID'); return; }
          var st = $('brCrawlStatus');
          st.className = 'br-mgmt-tip';
          st.textContent = '已提交 ' + ids.length + ' 个任务，正在跟踪…';
          function cleanupSucceeded() {
            return apiJson('/api/portal/crawl/succeeded-ids', { method: 'POST',
              body: { site_id: siteId, novel_ids: ids }
            }).then(function (d) {
              var ok = (d.succeeded || []).map(String);
              if (!ok.length) { return; }
              var ta = $('brCrawlIds');
              if (ta) {
                ta.value = ta.value.split(/[\s,，;；]+/).filter(function (x) {
                  return ok.indexOf(x) < 0;
                }).join(', ');
              }
              var box = $('brCrawlDetected');
              if (box) {
                Array.prototype.forEach.call(box.querySelectorAll('[data-novel-id]'), function (row) {
                  if (ok.indexOf(row.getAttribute('data-novel-id')) >= 0 && row.parentNode) {
                    row.parentNode.removeChild(row);
                  }
                });
              }
              st.textContent += ' · 已清理 ' + ok.length + ' 个爬取成功 ID';
            }).catch(function () {});
          }
          apiJson('/api/crawls/run', { method: 'POST',
            body: { site_id: siteId, novel_ids: ids } }).then(function (d) {
            st.textContent = '任务已启动：' + (d.task_id || '') + '（共 ' + (d.total || ids.length) + ' 本）';
            var tries = 0;
            var timer = setInterval(function () {
              tries++;
              apiJson('/api/crawls/tasks/' + encodeURIComponent(d.task_id))
                .then(function (t) {
                  var status = t.status || 'unknown';
                  st.textContent = '任务状态：' + status +
                    ' · 进度 ' + (t.progress || 0) + '/' + (t.total || ids.length);
                  if (['succeeded', 'completed', 'failed', 'done', 'success'].indexOf(status) >= 0) {
                    clearInterval(timer);
                    cleanupSucceeded().then(function () {
                      $('brCrawlRefresh').click();
                      if (window.BRPortalMgmt) { window.BRPortalMgmt.refresh(); }
                    });
                  } else if (status === 'cancelled' || tries >= 60) {
                    clearInterval(timer);
                    $('brCrawlRefresh').click();
                    if (window.BRPortalMgmt) { window.BRPortalMgmt.refresh(); }
                  }
                }).catch(function () { clearInterval(timer); });
            }, 2000);
          }).catch(function (e) { st.className = 'br-mgmt-err'; st.textContent = e.message; });
        };
      }).catch(function (e) { openModal('爬取管理', ''); showErr(e.message); });
  }

  /* ---------- 一键爬取（与 Python 端同一规则） ---------- */
  var oneClickTimer = null;
  function showOneClickCrawl() {
    if (typeof modalCleanup === 'function') {
      var oldCleanup = modalCleanup; modalCleanup = null; oldCleanup();
    }
    openModal('一键爬取',
      '<div class="br-mgmt-tip">为所有开启「一键爬取」的网站自动抓取列表页、增量去重并启动爬取任务（与 Python 端一键爬取同一规则）。</div>' +
      '<div class="br-mgmt-inline"><button type="button" id="brOneClickStart">开始一键爬取</button>' +
      '<span id="brOneClickState" style="color:#667085">正在载入…</span></div>' +
      '<div class="br-mgmt-list-item" id="brOneClickSummary"></div>' +
      '<h4>各站点进度</h4><div class="br-mgmt-list" id="brOneClickSites"></div>');
    var wasRunning = false;
    var statusText = {
      waiting: '等待中', fetching: '抓取列表…', started: '已启动任务',
      no_new_books: '无新书', done: '已完成', task_failed: '任务失败', error: '失败'
    };
    function render(d) {
      var running = !!d.running;
      var st = $('brOneClickState');
      if (st) { st.textContent = running ? '一键爬取进行中' : (d.started_at ? '本轮已结束' : '未开始'); }
      var btn = $('brOneClickStart');
      if (btn) { btn.disabled = running; btn.textContent = running ? '爬取中…' : '开始一键爬取'; }
      var sum = d.summary || {};
      var sBox = $('brOneClickSummary');
      if (sBox) {
        sBox.textContent = '启用站点 ' + (sum.site_count || 0) +
          ' · 新增书籍 ' + (sum.new_count || 0) +
          ' · 爬取成功 ' + (sum.success_count || 0) +
          ' · 失败 ' + (sum.failed_count || 0);
      }
      var box = $('brOneClickSites');
      if (box) {
        box.innerHTML = '';
        (d.sites || []).forEach(function (s) {
          var row = document.createElement('div');
          row.className = 'br-mgmt-list-item';
          var span = document.createElement('span');
          span.textContent = s.site_name + ' · ' + (statusText[s.status] || s.status) +
            (s.new_count ? ' · 新增 ' + s.new_count : '') +
            (s.success_count ? ' · 成功 ' + s.success_count : '') +
            (s.failed_count ? ' · 失败 ' + s.failed_count : '') +
            (s.message ? ' · ' + s.message : '');
          span.title = span.textContent;
          row.appendChild(span); box.appendChild(row);
        });
        if (!(d.sites || []).length) {
          box.innerHTML = '<div class="br-mgmt-list-item">暂无开启一键爬取的网站</div>';
        }
      }
      if (wasRunning && !running) {
        if (window.BRPortalRefresh) { window.BRPortalRefresh(); }
        if ($('brCrawlRefresh')) { $('brCrawlRefresh').click(); }
      }
      wasRunning = running;
    }
    function stopPoll() { if (oneClickTimer) { clearInterval(oneClickTimer); oneClickTimer = null; } }
    function startPoll() { stopPoll(); oneClickTimer = setInterval(poll, 2000); }
    function poll() {
      apiJson('/api/portal/one-click-crawl/status').then(function (d) {
        render(d);
        if (!d.running) { stopPoll(); }
      }).catch(function (e) {
        var st = $('brOneClickState');
        if (st) { st.textContent = '状态读取失败：' + e.message; }
        stopPoll();
      });
    }
    modalCleanup = stopPoll;
    $('brOneClickStart').onclick = function () {
      var st = $('brOneClickState');
      if (st) { st.textContent = '正在启动一键爬取…'; }
      apiJson('/api/portal/one-click-crawl/start', { method: 'POST', body: {} })
        .then(function (d) { render(d); startPoll(); })
        .catch(function (e) { if (st) { st.textContent = '启动失败：' + e.message; } });
    };
    poll();
  }

  /* ---------- 合并书籍 ---------- */
  function orderedPicker(keys, title) {
    var books = currentBooks.filter(function (b) { return keys.indexOf(b.book_key) >= 0; });
    keys.forEach(function (k) {
      if (!books.some(function (b) { return b.book_key === k; })) {
        books.push({ book_key: k, title: k });
      }
    });
    var order = books.map(function (b) { return b.book_key; });
    openModal(title || '合并书籍',
      '<label>新书名</label><input type="text" id="brMergeTitle" value="' + esc(books[0] ? books[0].title : '') + '">' +
      '<h4>合并顺序（可上移 / 下移）</h4><div class="br-mgmt-list" id="brMergeOrder"></div>' +
      '<div class="br-mgmt-actions"><button type="button" id="brMergeRun">开始合并</button>' +
      '<button type="button" id="brMergeCancel">取消</button></div>');
    function render() {
      var box = $('brMergeOrder');
      box.innerHTML = '';
      order.forEach(function (k, i) {
        var b = books.filter(function (x) { return x.book_key === k; })[0] || {};
        var row = document.createElement('div');
        row.className = 'br-mgmt-list-item';
        var s = document.createElement('span');
        s.textContent = (i + 1) + '. ' + (b.title || k);
        var right = document.createElement('span');
        var up = document.createElement('button'); up.textContent = '↑';
        var down = document.createElement('button'); down.textContent = '↓';
        var del = document.createElement('button'); del.textContent = '移除';
        up.disabled = i === 0; down.disabled = i === order.length - 1;
        up.onclick = function () { var t = order[i - 1]; order[i - 1] = order[i]; order[i] = t; render(); };
        down.onclick = function () { var t = order[i + 1]; order[i + 1] = order[i]; order[i] = t; render(); };
        del.onclick = function () { order.splice(i, 1); render(); };
        right.appendChild(up); right.appendChild(down); right.appendChild(del);
        row.appendChild(s); row.appendChild(right); box.appendChild(row);
      });
    }
    render();
    $('brMergeCancel').onclick = closeModal;
    $('brMergeRun').onclick = function () {
      if (order.length < 2) { showErr('请至少保留 2 本书'); return; }
      var btn = $('brMergeRun');
      btn.disabled = true; btn.textContent = '正在合并…';
      apiJson('/api/portal/merge', { method: 'POST', body: {
        book_keys: order, title: $('brMergeTitle').value.trim()
      }}).then(function (d) {
        closeModal();
        say('合并完成：' + ((d.book && d.book.title) || '新书已入库'));
        if (window.BRPortalMgmt) { window.BRPortalMgmt.refresh(); }
      }).catch(function (e) { btn.disabled = false; btn.textContent = '开始合并'; showErr(e.message); });
    };
  }

  /* ---------- 补足缺失章节 ---------- */
  function showFillMissing(keys) {
    var pool = currentBooks.filter(function (b) { return b.book_key; });
    var opts = pool.map(function (b) {
      return '<option value="' + esc(b.book_key) + '">' + esc(b.title || b.book_key) + '</option>';
    }).join('');
    var html = '<h4>选择目标书（有缺章）与候选书（补足来源）</h4>' +
      '<label>目标书籍</label><select id="brFillTarget">' + opts + '</select>' +
      '<label>候选书籍（可多选，Ctrl/⌘ 多选）</label>' +
      '<select id="brFillCandidates" multiple size="8">' + opts + '</select>' +
      '<div class="br-mgmt-actions"><button type="button" id="brFillAnalyze">分析缺失章节</button></div>' +
      '<div id="brFillResult"></div>';
    openModal('补足缺失章节', html);
    var k = keys && keys[0];
    if (k) { safe(function () { $('brFillTarget').value = k; }); }
    $('brFillAnalyze').onclick = function () {
      var target = $('brFillTarget').value;
      var cands = Array.prototype.map.call($('brFillCandidates').selectedOptions || [], function (o) { return o.value; })
        .filter(function (x) { return x !== target; });
      var box = $('brFillResult');
      box.className = 'br-mgmt-tip'; box.textContent = '正在分析章节…';
      apiJson('/api/portal/fill-missing/analyze', { method: 'POST',
        body: { target: target, candidates: cands } }).then(function (d) {
        var matches = (d.candidates || []).filter(function (c) { return c.matched_count > 0; });
        var html2 = '<div>目标书《' + esc((d.target || {}).title || '') + '》章节范围 ' +
          esc(((d.target || {}).range || []).join('–') || '未知') +
          '，缺失 ' + (d.missing || []).length + ' 章：' +
          esc((d.missing || []).slice(0, 20).join('、')) + '</div>';
        html2 += matches.length
          ? '<div class="br-mgmt-tip">候选书中可补齐：' + matches.map(function (m) {
              return esc(m.title || m.book_key) + '（' + m.matched_count + ' 章）';
            }).join('；') + '</div>'
          : '<div class="br-mgmt-err">候选书中没有匹配到缺失章节，请换候选书或先爬取缺章。</div>';
        html2 += '<div class="br-mgmt-actions"><button type="button" id="brFillRun" ' +
          (matches.length ? '' : 'disabled') + '>生成补足新书</button></div>';
        box.className = '';
        box.innerHTML = html2;
        $('brFillRun').onclick = function () {
          var btn = $('brFillRun');
          btn.disabled = true; btn.textContent = '正在生成…';
          apiJson('/api/portal/fill-missing/execute', { method: 'POST',
            body: { target: target, candidates: matches.map(function (m) { return m.book_key; }) }
          }).then(function (r) {
            closeModal();
            say('已补足 ' + (r.filled_count || 0) + ' 章，新书《' + ((r.book && r.book.title) || '') + '》已入库');
            if (window.BRPortalMgmt) { window.BRPortalMgmt.refresh(); }
          }).catch(function (e) { btn.disabled = false; btn.textContent = '生成补足新书'; showErr(e.message); });
        };
      }).catch(function (e) { box.className = 'br-mgmt-err'; box.textContent = e.message; });
    };
  }

  /* ---------- 多选与文件列表渲染 ---------- */
  function updateSelectBar() {
    var keys = Object.keys(selected).filter(function (k) { return selected[k]; });
    var bar = $('brMgmtSelectBar');
    if (bar) { bar.classList.toggle('show', mgmtMode); }
    var cnt = $('brMgmtSelectedCount');
    if (cnt) { cnt.textContent = '已选 ' + keys.length + ' 本'; }
    var root = $('portalRoot');
    if (root) { root.classList.toggle('br-mgmt-active', mgmtMode); }
    var all = $('brMgmtSelectAll');
    if (all) {
      all.checked = !!(currentBooks.length && keys.length >= currentBooks.length);
    }
    Array.prototype.forEach.call(document.querySelectorAll('.book-card, .br-file-row.data'), function (el) {
      var key = el.getAttribute('data-book-key') || '';
      el.classList.toggle('selected', !!selected[key]);
      var cb = el.querySelector('.br-mgmt-check input');
      if (cb) { cb.checked = !!selected[key]; }
    });
  }
  function toggleSelect(key, on) {
    if (on) { selected[key] = true; } else { delete selected[key]; }
    updateSelectBar();
  }
  function setMgmtMode(on) {
    mgmtMode = !!on;
    var btn = $('brMgmtSelectBtn');
    if (btn) { btn.classList.toggle('active', mgmtMode); }
    updateSelectBar();
    if (window.BRPortalMgmt) { window.BRPortalMgmt.afterRender(lastItems); }
  }
  function attachCardChecks() {
    if (!mgmtMode) { return; }
    Array.prototype.forEach.call(document.querySelectorAll('#bookGrid .book-card'), function (card) {
      if (card.querySelector('.br-mgmt-check')) { return; }
      var key = card.getAttribute('data-book-key');
      if (!key) { return; }
      var label = document.createElement('label');
      label.className = 'br-mgmt-check';
      var cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.checked = !!selected[key];
      cb.addEventListener('click', function (e) { e.stopPropagation(); });
      cb.addEventListener('change', function () { toggleSelect(key, cb.checked); });
      label.appendChild(cb);
      card.appendChild(label);
    });
  }
  /* ---------- 文件列表表头排序（全库 ORDER BY + 分页，对齐 Python 端） ---------- */
  var fileSort = { column: '', reverse: true };
  function syncFileSortHeaders() {
    var hs = safe(function () { return window.BRPortalHeaderSort && window.BRPortalHeaderSort(); });
    fileSort = (hs && hs.column)
      ? { column: hs.column, reverse: !!hs.reverse }
      : { column: '', reverse: true };
    updateFileSortHeaders();
  }
  function updateFileSortHeaders() {
    var cells = document.querySelectorAll('#brFileList .br-file-row.head [data-sort]');
    Array.prototype.forEach.call(cells, function (cell) {
      var col = cell.getAttribute('data-sort');
      if (!cell.getAttribute('data-label')) { cell.setAttribute('data-label', cell.textContent.trim()); }
      var label = cell.getAttribute('data-label');
      if (col === fileSort.column) {
        cell.textContent = label + (fileSort.reverse ? ' ▼' : ' ▲');
        cell.setAttribute('data-sort-dir', fileSort.reverse ? 'desc' : 'asc');
        cell.setAttribute('aria-sort', fileSort.reverse ? 'descending' : 'ascending');
      } else {
        cell.textContent = label;
        cell.removeAttribute('data-sort-dir');
        cell.removeAttribute('aria-sort');
      }
    });
  }
  function bindFileSortHeaders() {
    var cells = document.querySelectorAll('#brFileList .br-file-row.head [data-sort]');
    Array.prototype.forEach.call(cells, function (cell) {
      cell.addEventListener('click', function () {
        var col = cell.getAttribute('data-sort');
        if (fileSort.column === col) { fileSort.reverse = !fileSort.reverse; }
        else { fileSort.column = col; fileSort.reverse = true; }
        updateFileSortHeaders();
        if (typeof window.BRPortalSetHeaderSort === 'function') {
          window.BRPortalSetHeaderSort(col, fileSort.reverse);
        }
      });
    });
    syncFileSortHeaders();
  }
  function renderFileRows(items) {
    var box = $('brFileRows');
    if (!box) { return; }
    box.innerHTML = '';
    (items || []).forEach(function (b) {
      var key = b.book_key;
      if (!key) { return; }
      var row = document.createElement('div');
      row.className = 'br-file-row data' + (selected[key] ? ' selected' : '');
      row.setAttribute('data-book-key', key);
      var title = String(b.title || b.novel_title || b.name || '未命名');
      var pct = Math.round(Number(b.reading_progress || 0) * 100);
      var cats = String(b.categories || '').split(',').map(function (x) { return x.trim(); }).filter(Boolean).join(' | ');
      var cells = [
        title, b.author || '—', b.format || '—', fmtSize(b.file_size),
        cats || b.tags || '—', pct > 0 ? pct + '%' : '—', fmtDate(b.add_date)
      ];
      cells.forEach(function (text, i) {
        var d = document.createElement('div');
        d.className = 'br-file-cell' +
          (i === 0 ? ' title' : (i === 4 ? ' cats muted' : (i > 1 ? ' muted' : '')));
        d.textContent = text;
        d.title = text;
        if (i === 1) {
          var rawAuthor = String(b.author || '').trim();
          var unknown = safe(function () {
            return window.BRPortalIsUnknownAuthor && window.BRPortalIsUnknownAuthor(rawAuthor);
          });
          var an = (unknown || !rawAuthor) ? '未知作者' : rawAuthor;
          d.classList.add('author', 'br-author-link');
          d.title = safe(function () { return window.BRPortalAuthorTip; }) || '点击筛选该作者全部书籍';
          d.tabIndex = 0;
          d.addEventListener('click', function (e) {
            e.stopPropagation();
            if (window.BRPortalFilterAuthor) { window.BRPortalFilterAuthor(an); }
          });
          d.addEventListener('keydown', function (e) {
            if (e.key === 'Enter' || e.key === ' ') {
              e.preventDefault(); e.stopPropagation();
              if (window.BRPortalFilterAuthor) { window.BRPortalFilterAuthor(an); }
            }
          });
        }
        row.appendChild(d);
      });
      var acts = document.createElement('div');
      acts.className = 'br-file-actions';
      if (mgmtMode) {
        var lb = document.createElement('label');
        lb.className = 'br-mgmt-check';
        var cb = document.createElement('input');
        cb.type = 'checkbox'; cb.checked = !!selected[key];
        cb.addEventListener('click', function (e) { e.stopPropagation(); });
        cb.addEventListener('change', function () { toggleSelect(key, cb.checked); });
        lb.appendChild(cb); acts.appendChild(lb);
      }
      [['预览', showPreview, false], ['详情', showDetail, false],
       ['补足', function (k) { showFillMissing([k]); }, true],
       ['编辑', showEdit, false], ['删除', confirmDelete, true]].forEach(function (a) {
        var btn = document.createElement('button');
        btn.type = 'button'; btn.textContent = a[0];
        if (a[0] === '删除') { btn.className = 'danger'; }
        btn.addEventListener('click', function (e) {
          e.stopPropagation();
          a[1](a[2] ? [key] : key);
        });
        acts.appendChild(btn);
      });
      row.appendChild(acts);
      row.addEventListener('click', function () {
        if (mgmtMode) { toggleSelect(key, !selected[key]); return; }
        if (window.BRAppRouter) {
          window.BRAppRouter.showReader(key, '', true, title);
        }
      });
      box.appendChild(row);
    });
    fillMissingFileSizes(items, box);
  }
  var _sizeFillPending = {};
  /* 离线/本地缓存中的旧书单可能没有 file_size：按 book_key 向后端补齐真实大小 */
  function fillMissingFileSizes(items, box) {
    var need = [];
    (items || []).forEach(function (b) {
      var key = b.book_key;
      if (!key || Number(b.file_size || 0) > 0 || _sizeFillPending[key]) { return; }
      _sizeFillPending[key] = true;
      need.push(key);
    });
    need.forEach(function (key) {
      apiJson('/api/portal/books/' + encodeURIComponent(key)).then(function (d) {
        var sz = Number((d.item && d.item.file_size) || 0);
        if (sz <= 0) { return; }
        [lastItems, currentBooks].forEach(function (arr) {
          (arr || []).forEach(function (x) { if (x && x.book_key === key) { x.file_size = sz; } });
        });
        if (fileSort.column === 'size') { renderFileRows(lastItems); return; }
        var rows = box.querySelectorAll('.br-file-row.data');
        for (var i = 0; i < rows.length; i++) {
          if (rows[i].getAttribute('data-book-key') === key) {
            var cell = rows[i].querySelectorAll('.br-file-cell')[3];
            if (cell) {
              cell.textContent = fmtSize(sz);
              cell.title = fmtSize(sz);
            }
            break;
          }
        }
      }).catch(function () {}).then(function () { delete _sizeFillPending[key]; });
    });
  }

  function attachCardActions() {
    Array.prototype.forEach.call(document.querySelectorAll('#bookGrid .book-card'), function (card) {
      if (card.querySelector('.br-card-actions')) { return; }
      var key = card.getAttribute('data-book-key');
      if (!key) { return; }
      var box = document.createElement('div');
      box.className = 'br-card-actions';
      [['预览', showPreview, false], ['详情', showDetail, false],
       ['补足缺章', function (k) { showFillMissing([k]); }, true],
       ['编辑', showEdit, false], ['删除', confirmDelete, true]].forEach(function (a) {
        var btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'br-card-act' + (a[0] === '删除' ? ' danger' : '') +
          (a[0] === '补足缺章' ? ' br-card-fill' : '');
        btn.textContent = a[0];
        btn.addEventListener('click', function (e) {
          e.stopPropagation();
          a[1](a[2] ? [key] : key);
        });
        box.appendChild(btn);
      });
      card.appendChild(box);
      card.classList.add('has-card-actions');
    });
  }

  window.BRPortalMgmt = {
    afterRender: function (items) {
      if (items) { lastItems = items; currentBooks = items; }
      syncFileSortHeaders();
      applyViewMode();
      attachCardActions();
      attachCardChecks();
      renderFileRows(lastItems);
      updateSelectBar();
    },
    refresh: function () {
      selected = {};
      var fn = safe(function () { return window.BRPortalRefresh; });
      if (typeof fn === 'function') { fn(); }
      else if (typeof window.loadBooks === 'function') { window.loadBooks(); }
      else { location.reload(); }
    },
    openDetail: showDetail,
    openPreview: showPreview,
    openEdit: showEdit,
    openEditor: openEditor,
    openCrawl: showCrawlManager,
    openOneClick: showOneClickCrawl,
    openMerge: orderedPicker,
    openFill: showFillMissing,
    deleteBooks: confirmDelete,
    syncFileSortHeaders: syncFileSortHeaders,
    selectedKeys: function () { return Object.keys(selected).filter(function (k) { return selected[k]; }); }
  };

  function init() {
    var root = $('portalRoot');
    if (!root) { return; }
    var actions = $('brPortalHeroActions');
    if (actions && !$('brMgmtMenuBtn')) {
      /* 新增管理入口收敛为单个「管理」下拉，避免顶部 12 个既有按钮被挤成竖排 */
      var wrap = document.createElement('div');
      wrap.className = 'br-mgmt-wrap';
      var trigger = document.createElement('button');
      trigger.type = 'button'; trigger.id = 'brMgmtMenuBtn';
      trigger.className = 'br-portal-icon-btn br-mgmt-btn';
      trigger.textContent = '管理 ▾';
      trigger.title = '书籍管理';
      var menu = document.createElement('div');
      menu.className = 'br-mgmt-menu'; menu.id = 'brMgmtMenu';
      /* hero 有 overflow:hidden 与层叠上下文，菜单挂到 body 以 fixed 定位避免被裁切/遮挡 */
      document.body.appendChild(menu);
      var defs = [
        ['brCrawlBtn', '爬取管理', showCrawlManager],
        ['brOneClickBtn', '一键爬取', showOneClickCrawl],
        ['brMergeBtn', '合并书籍', function () { orderedPicker(window.BRPortalMgmt.selectedKeys(), '合并书籍'); }],
        ['brMgmtSelectBtn', '多选管理', function () { setMgmtMode(!mgmtMode); }],
        ['brViewToggleBtn', '文件列表', function () { setViewMode(viewMode() === 'file' ? 'card' : 'file'); }]
      ];
      defs.forEach(function (def) {
        var item = document.createElement('button');
        item.type = 'button'; item.id = def[0]; item.textContent = def[1];
        item.addEventListener('click', function () {
          menu.classList.remove('show');
          def[2]();
        });
        menu.appendChild(item);
      });
      function placeMenu() {
        var r = trigger.getBoundingClientRect();
        menu.style.top = Math.round(r.bottom + 6) + 'px';
        menu.style.left = Math.round(Math.max(8, Math.min(window.innerWidth - menu.offsetWidth - 8, r.right - menu.offsetWidth))) + 'px';
      }
      trigger.addEventListener('click', function (e) {
        e.stopPropagation();
        var opening = !menu.classList.contains('show');
        menu.classList.toggle('show', opening);
        if (opening) { placeMenu(); }
      });
      document.addEventListener('click', function (e) {
        if (!wrap.contains(e.target) && !menu.contains(e.target)) { menu.classList.remove('show'); }
      });
      window.addEventListener('scroll', function () { if (menu.classList.contains('show')) { placeMenu(); } }, true);
      wrap.appendChild(trigger);
      actions.appendChild(wrap);
    }
    var bind = function (id, fn) { var el = $(id); if (el) { el.addEventListener('click', fn); } };
    bind('brMgmtClose', closeModal);
    bind('brMgmtModal', function (e) { if (e.target === $('brMgmtModal')) { closeModal(); } });
    bind('brMgmtSelectAll', function () {
      var on = !!($('brMgmtSelectAll') && $('brMgmtSelectAll').checked);
      currentBooks.forEach(function (b) { if (b.book_key) { selected[b.book_key] = on; } });
      updateSelectBar();
    });
    bind('brMgmtSelectExit', function () { setMgmtMode(false); });
    bind('brMgmtDoMerge', function () {
      var keys = window.BRPortalMgmt.selectedKeys();
      if (keys.length < 2) { say('请至少勾选 2 本书'); return; }
      orderedPicker(keys, '合并书籍');
    });
    bind('brMgmtDoFill', function () { showFillMissing(window.BRPortalMgmt.selectedKeys()); });
    bind('brMgmtDoDelete', function () { confirmDelete(window.BRPortalMgmt.selectedKeys()); });
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && $('brMgmtModal') && $('brMgmtModal').classList.contains('show')) { closeModal(); }
    });
    window.addEventListener('resize', applyViewMode);
    applyViewMode();
    bindFileSortHeaders();
  }
  if (document.readyState === 'loading') { document.addEventListener('DOMContentLoaded', init); }
  else { init(); }
})();
"""
