"""
浏览器阅读器 Web 端资源
========================

本模块提供「局域网访问 + 在线/离线并存 + 手机/平板自适应」所需的前端资源，
全部以字符串常量形式提供，由两处消费：

* ``BrowserReader.create_reader_html()``：把 :data:`RESPONSIVE_CSS` /
  :data:`MOBILE_HTML` / :data:`READER_WEB_JS` 注入到原有的 file:// 单文件页面，
  因此桌面端行为完全不变，手机/平板只是多出响应式布局与独立设置页。
* ``BrowserReaderServerManager`` 的 ``/``、``/reader``、``/sw.js`` 路由：
  返回 :func:`build_portal_html` 生成的局域网书库入口页与 Service Worker。

设计要点
--------
* **同一个页面、同一套功能**：不区分「在线版 / 离线版」。页面始终可读
  （正文内嵌 HTML + IndexedDB 缓存），在线时自动同步书库/进度，后端关闭后
  自动降级为本地缓存，恢复在线后自动补传，用户无需切换任何模式。
* **动态后端地址**：HTTP 页面以 ``location.origin`` 为后端，``file://`` 页面
  沿用生成时注入的绝对地址，避免 ``0.0.0.0``/端口转发导致移动端连不上。
* **移动端设置独立页**：窄屏隐藏桌面工具栏，改为底部导航 + 全屏设置视图，
  复用阅读器现有的 ``changeFontSize`` / ``applySettings`` 等全局函数，不重写逻辑。
"""

from __future__ import annotations

import json
import struct
import zlib
from functools import lru_cache
from typing import Any, Dict, List, Optional

# --------------------------------------------------------------------------- #
# 0. PWA 图标（P6.12）：纯标准库生成 PNG，不引入外部图片/二进制资源
# --------------------------------------------------------------------------- #
PWA_ICON_SIZES = (192, 512)
PWA_ICON_PATH_PREFIX = "/icons/icon-"
_ICON_BG = (47, 124, 246)      # 与 manifest theme_color 一致
_ICON_FG = (255, 255, 255)


def pwa_manifest_icons() -> List[Dict[str, str]]:
    """manifest 的 icons 字段单一真源；路由 path 由同一组尺寸派生。"""
    return [
        {"src": f"{PWA_ICON_PATH_PREFIX}{size}.png", "sizes": f"{size}x{size}",
         "type": "image/png", "purpose": "any maskable"}
        for size in PWA_ICON_SIZES
    ]


@lru_cache(maxsize=8)
def pwa_icon_png(size: int) -> bytes:
    """生成指定边长的方形 PWA 图标 PNG（RGB、无 alpha、纯标准库编码）。

    图案为主题色底 + 白色左右书页 + 中缝，四周留出 maskable 安全边距；
    同一尺寸只生成一次并缓存，供 ``/icons/icon-<size>.png`` 直接返回。
    """
    if size <= 0:
        raise ValueError("icon size must be positive")
    pad = size * 0.18
    left, right = pad, size - pad
    top, bottom = size * 0.24, size * 0.78
    mid = size / 2
    spine = max(1.0, size * 0.018)
    rows = bytearray()
    for y in range(size):
        rows.append(0)  # PNG filter type: None
        for x in range(size):
            inside = left <= x < right and top <= y < bottom
            if inside and abs(x - mid) > spine:
                # 页面上下与外侧留一圈主题色描边，形成书本轮廓
                edge = max(1.0, size * 0.012)
                is_border = (x < left + edge or x > right - edge or
                             y < top + edge or y > bottom - edge)
                color = _ICON_BG if is_border else _ICON_FG
            else:
                color = _ICON_BG
            rows.extend(color)

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return (struct.pack(">I", len(payload)) + tag + payload +
                struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) +
            chunk(b"IDAT", zlib.compress(bytes(rows), 9)) + chunk(b"IEND", b""))

# --------------------------------------------------------------------------- #
# 1. 响应式样式（桌面端零影响，全部规则包在 @media 内）
# --------------------------------------------------------------------------- #
RESPONSIVE_CSS = r"""
/* ===== 浏览器阅读器：平板 / 手机自适应（仅在窄屏生效） ===== */
.br-mobile-nav, .br-settings-view, .br-portal-offline-reader { display: none; }
/* 书库页顶部的「设置」入口：宽屏没有底部导航，用按钮打开同一个独立设置页 */
.br-portal-settings-btn { display: none; }

/* 局域网书库入口页的基础布局：必须对所有视口生效。
   之前误放在 max-width:768px 内，Pad / 桌面端会退化成无栅格、无卡片样式的裸列表。 */
.br-portal { max-width: 1100px; margin: 0 auto; padding: 16px; }
.br-portal-head { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; margin-bottom: 12px; }
.br-portal-head h1 { font-size: 20px; margin: 0; flex: 1 1 180px; }
.br-portal input[type=search] { width: 100%; box-sizing: border-box; min-height: 44px; padding: 8px 12px; border-radius: 10px; border: 1px solid var(--br-nav-border, #ddd); background: var(--br-card-bg, #fff); color: inherit; }
.br-portal .book-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: 12px; margin-top: 12px; }
.br-portal .book-card { padding: 14px; border-radius: 12px; background: var(--br-card-bg, #fff); border: 1px solid var(--br-nav-border, #e6e6e6); cursor: pointer; }
.br-portal .book-card h3 { margin: 0 0 6px; font-size: 15px; word-break: break-all; }
.br-portal .book-card p { margin: 0; font-size: 12px; opacity: .65; }
.br-portal-empty { padding: 40px 12px; text-align: center; opacity: .65; }
.br-portal-offline-reader {
    position: fixed; inset: 0; z-index: 4500; overflow-y: auto;
    background: var(--reader-bg, var(--br-page-bg, #fff));
    color: var(--reader-text, var(--br-page-fg, #222));
}
.br-portal-offline-reader .br-offline-body { max-width: 820px; margin: 0 auto; padding: 20px 16px 100px; line-height: 1.8; word-wrap: break-word; }
.br-portal-offline-reader .br-offline-body img { max-width: 100%; height: auto; }
/* 本地书面板复用统一阅读工具栏：把返回按钮、书名、功能按钮整合到同一条 sticky 工具栏，
   避免桌面端出现「← 孤零零独占一行 + 标题另起一行」的割裂布局。 */
.br-offline-toolbar {
  position: sticky; top: 0; z-index: 2;
  display: flex; flex-wrap: wrap; gap: 6px; align-items: center;
  padding: 8px 12px; background: var(--br-card-bg, #fff);
  border-bottom: 1px solid var(--br-nav-border, #ddd);
}
.br-offline-toolbar button {
  cursor: pointer; padding: 5px 10px; border-radius: 14px;
  border: 1px solid var(--br-nav-border, #ddd);
  background: transparent; color: inherit; font-size: 13px;
}
.br-offline-toolbar button:hover { background: rgba(128,128,128,.12); }
.br-offline-toolbar #offlineBack { font-size: 18px; line-height: 1; }
.br-offline-toolbar .br-offline-title {
  flex: 1; min-width: 0; font-size: 15px; font-weight: 600; padding: 0 6px;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}

@media (max-width: 1024px) {
    html, body { -webkit-text-size-adjust: 100%; }
    body.br-web { max-width: 100% !important; padding-left: 16px !important; padding-right: 16px !important; }
    .br-web .toolbar { gap: 10px !important; padding: 8px 12px !important; overflow-x: auto; flex-wrap: nowrap !important; justify-content: flex-start !important; }
    /* 窄屏改为横向滚动：子项必须保持固有宽度且文字不换行，否则会被 flex 压成竖条、文字逐字换行 */
    .br-web .toolbar > * { flex: 0 0 auto !important; white-space: nowrap; }
    .br-web .settings-panel { max-width: min(680px, 94vw) !important; }
    .br-web .toc-container { width: 230px !important; }
}

@media (max-width: 768px) {
    /* 底部导航栏占位：所有贴底浮动元素统一按此偏移上移，避免互相遮挡。
       变量只在本媒体查询内定义，宽屏时不存在，桌面端自动回到各元素原始定位。 */
    :root {
        --br-nav-h: 64px;
        --br-nav-safe: env(safe-area-inset-bottom, 0px);
        --br-nav-offset: calc(var(--br-nav-h) + var(--br-nav-safe));
    }

    /* --- 正文：全宽、触屏友好 ---
       字号 / 行高必须完全交给阅读器设置（applySettings 写入 body 内联样式）。
       这里曾写死 17px / 1.8 并加 !important，内联样式优先级低于 !important，
       导致窄屏下 A+/A- 与设置页的字号、行高滑块全部失效；宽屏不受影响。
       默认值沿用主模板 body 的 18px / 1.8，加载后由 applySettings 覆盖。 */
    html.br-compact body, .br-web body {
        max-width: 100% !important;
        padding: 12px 14px calc(76px + var(--br-nav-safe)) 14px !important;
    }
    /* 嵌入统一外壳时，顶部右上角有菜单圆点、展开时还有整条顶栏；
       给正文留出 60px 顶距，避免章节标题第一行被圆点/顶栏压住。 */
    html.br-compact body.br-shell-embedded,
    body.br-web.br-shell-embedded { padding-top: 60px !important; }
    .br-compact .content, .br-web .content {
        margin-top: 12px !important; padding-bottom: 70px !important;
        max-width: 100% !important; word-wrap: break-word;
    }
    .br-compact .content img, .br-web .content img { max-width: 100% !important; height: auto !important; }

    /* --- 桌面专属浮层：手机端隐藏，改由底部导航 / 设置页提供入口 --- */
    .br-compact .toolbar, .br-web .toolbar,
    .br-compact .toolbar-toggle-container, .br-web .toolbar-toggle-container,
    .br-compact .minimap-container, .br-web .minimap-container,
    .br-compact .minimap-toggle, .br-web .minimap-toggle,
    .br-compact .keyboard-hint, .br-web .keyboard-hint,
    .br-compact .reading-stats, .br-web .reading-stats,
    .br-compact .reading-stats-enhanced, .br-web .reading-stats-enhanced,
    .br-compact .backend-port-badge, .br-web .backend-port-badge,
    .br-compact #nightModeToggle, .br-web #nightModeToggle,
    .br-compact #paginationModeToggle, .br-web #paginationModeToggle { display: none !important; }

    /* --- 编辑 / 锁屏 / 进度：手机上移到导航栏之上，不再盖住底部设置栏 ---
       原本 #brLockFab(bottom:16px) 与 #brEditFab(bottom:72px) 是 ID 选择器且
       z-index 高达 99999 / INT_MAX，会绘制在导航栏(z:3500)之上；桌面端这些
       规则不生效，自动恢复 16px / 72px。两者仍保持 56px 的原有间距。 */
    #brLockFab { bottom: calc(var(--br-nav-offset) + 12px) !important; }
    #brEditFab { bottom: calc(var(--br-nav-offset) + 68px) !important; }
    .br-compact .progress-info, .br-web .progress-info {
        bottom: calc(var(--br-nav-offset) + 16px) !important; right: 12px !important;
    }
    .br-compact .br-sync-panel, .br-web .br-sync-panel {
        bottom: calc(var(--br-nav-offset) + 12px) !important;
    }
    /* 导入指示器由 JS 写入内联 bottom，用 !important 覆盖 */
    #importFloatingIndicator { bottom: calc(var(--br-nav-offset) + 16px) !important; }

    /* --- 其余浮层改为贴边小按钮，偏移统一走变量（位置与原先一致） --- */
    /* 章节/书签按钮须高于右下角进度按钮(.progress-info: bottom nav+16px, 高约30px)，
       否则会被 z-index 更高的进度按钮盖住下半部分；这里上移到 nav+56px 留出间隙。 */
    .br-compact .toc-toggle-btn, .br-web .toc-toggle-btn {
        top: auto !important; bottom: calc(var(--br-nav-offset) + 56px) !important; right: 14px !important;
    }
    .br-compact .bookmark-btn, .br-web .bookmark-btn {
        top: auto !important; bottom: calc(var(--br-nav-offset) + 56px) !important; right: 68px !important;
    }
    /* 接口状态徽标的 z-index 全局高达 99998，会盖住移动端目录/设置弹窗(3100/3000)
       顶部的关闭按钮。手机端降到弹窗之下，并移到左侧，既不再遮挡关闭按钮，
       也不与右上角控件争夺位置；功能不变，仍可点击查看同步面板。
       嵌入统一外壳时，左上角还有外壳的菜单圆点与正文标题，徽标会与之重叠，
       因此隐藏徽标（外壳顶栏已提供相同状态），独立阅读页仍保留该入口。 */
    .br-compact .br-sync-badge, .br-web .br-sync-badge {
        z-index: 900 !important; top: 8px !important; right: auto !important; left: 8px !important;
    }
    body.br-shell-embedded .br-sync-badge { display: none !important; }
    .br-compact .auto-scroll-controls, .br-web .auto-scroll-controls,
    .br-compact .speech-controls, .br-web .speech-controls {
        left: 8px !important; right: 8px !important; width: auto !important;
        bottom: calc(var(--br-nav-offset) + 12px) !important;
        flex-wrap: wrap; justify-content: center;
    }

    /* --- 原有弹窗：手机端全屏化，避免 500px 居中框放不下 --- */
    .br-compact .settings-panel, .br-web .settings-panel {
        position: fixed !important; inset: 0 !important; transform: none !important;
        width: 100% !important; max-width: 100% !important; max-height: 100% !important;
        height: 100% !important; border: 0 !important; border-radius: 0 !important;
        overflow-y: auto !important; z-index: 3000 !important;
    }
    .br-compact .toc-container, .br-web .toc-container {
        position: fixed !important; inset: 0 0 0 auto !important;
        width: min(86vw, 340px) !important; top: 0 !important; right: 0 !important;
        height: 100% !important; max-height: 100% !important; z-index: 3100 !important;
    }
    .br-compact .search-container, .br-web .search-container {
        position: fixed !important; top: 8px !important; left: 8px !important; right: 8px !important;
        width: auto !important; z-index: 3200 !important;
    }
    .br-compact .pagination-controls, .br-web .pagination-controls {
        bottom: calc(var(--br-nav-offset) + 4px) !important;
        left: 8px !important; right: 8px !important; width: auto !important;
        justify-content: center;
    }
    /* 进度条贴在导航栏上沿，不占用导航栏本身 */
    .br-compact .progress-bar, .br-web .progress-bar { bottom: var(--br-nav-offset) !important; }
    .br-compact button, .br-web button,
    .br-compact select, .br-web select,
    .br-compact input[type=range], .br-web input[type=range] { min-height: 44px; }

    /* --- 底部导航（手机端主入口） --- */
    .br-mobile-nav {
        display: flex !important; position: fixed; left: 0; right: 0; bottom: 0;
        box-sizing: border-box; height: var(--br-nav-offset); z-index: 3500; align-items: stretch;
        background: var(--br-nav-bg, #ffffff); border-top: 1px solid var(--br-nav-border, #e2e4e8);
        padding-bottom: var(--br-nav-safe);
        box-shadow: 0 -2px 12px rgba(0,0,0,.08);
    }
    .br-mobile-nav button {
        flex: 1; border: 0; background: transparent; color: var(--br-nav-fg, #333);
        font-size: 12px; line-height: 1.2; display: flex; flex-direction: column;
        align-items: center; justify-content: center; gap: 3px; cursor: pointer;
    }
    .br-mobile-nav button .br-nav-icon { font-size: 20px; line-height: 1; }
    .br-mobile-nav button.active { color: #2f7cf6; font-weight: 700; }
    html.br-dark .br-mobile-nav { --br-nav-bg: #1c1e22; --br-nav-border: #333; --br-nav-fg: #e6e6e6; }

    /* --- 手机端独立设置页（全屏视图，不是浮层弹窗） --- */
    .br-settings-view {
        position: fixed; inset: 0; z-index: 4000; overflow-y: auto;
        background: var(--br-page-bg, #fafafa); color: var(--br-page-fg, #222);
        padding-bottom: calc(84px + env(safe-area-inset-bottom, 0px));
    }
    .br-settings-view.open { display: block !important; }
    .br-settings-head {
        position: sticky; top: 0; z-index: 2; display: flex; align-items: center; gap: 12px;
        padding: 12px 16px; background: inherit; border-bottom: 1px solid var(--br-nav-border, #e2e4e8);
    }
    .br-settings-head h2 { margin: 0; font-size: 18px; flex: 1; }
    .br-settings-head button { min-width: 44px; min-height: 44px; border: 0; background: transparent; color: inherit; font-size: 16px; }
    .br-settings-group { margin: 12px; padding: 14px; border-radius: 12px; background: var(--br-card-bg, #fff); box-shadow: 0 1px 3px rgba(0,0,0,.06); }
    .br-settings-group h3 { margin: 0 0 10px; font-size: 14px; opacity: .7; font-weight: 600; }
    .br-setting-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; min-height: 48px; padding: 6px 0; border-bottom: 1px solid var(--br-nav-border, #eee); flex-wrap: wrap; }
    .br-setting-row:last-child { border-bottom: 0; }
    .br-setting-row > label { flex: 1 1 120px; font-size: 15px; }
    .br-setting-row select, .br-setting-row input[type=text], .br-setting-row input[type=password] {
        flex: 1 1 160px; min-height: 40px; padding: 6px 10px; border-radius: 8px;
        border: 1px solid var(--br-nav-border, #ddd); background: var(--br-card-bg, #fff); color: inherit;
    }
    .br-setting-row input[type=range] { flex: 1 1 160px; min-height: 40px; }
    .br-setting-row input[type=number] {
        flex: 1 1 160px; min-height: 40px; max-width: 180px; padding: 6px 10px; border-radius: 10px;
        border: 1px solid var(--br-nav-border, #ddd); background: var(--br-card-bg, #fff); color: inherit;
        outline: none;
    }
    .br-setting-row input[type=number]:focus { border-color: var(--br-accent, #4f7cff); box-shadow: 0 0 0 3px var(--br-accent-soft, rgba(79,124,255,.10)); }
    .br-setting-row .br-value { font-size: 13px; opacity: .65; min-width: 42px; text-align: right; }
    .br-setting-actions { display: flex; flex-wrap: wrap; gap: 8px; }
    .br-setting-actions button {
        flex: 1 1 45%; min-height: 44px; border-radius: 10px; border: 1px solid var(--br-nav-border, #ddd);
        background: var(--br-card-bg, #fff); color: inherit; font-size: 14px;
    }
    .br-setting-actions button.primary { background: #2f7cf6; border-color: #2f7cf6; color: #fff; }
    .br-net-badge { display: inline-flex; align-items: center; gap: 6px; font-size: 13px; padding: 5px 10px; border-radius: 999px; }
    .br-net-badge.online { background: rgba(46,160,67,.14); color: #2ea043; }
    .br-net-badge.offline { background: rgba(220,80,60,.14); color: #d4503c; }
    html.br-dark .br-settings-view { --br-page-bg: #141619; --br-page-fg: #e8e8e8; --br-card-bg: #202329; --br-nav-border: #333; }

    /* --- 书库入口页：手机端单列 + 底部留出导航栏空间 --- */
    .br-portal { padding: 12px 12px calc(84px + var(--br-nav-safe)); }
    .br-portal .book-grid { grid-template-columns: 1fr; }
}

/* 全屏覆盖层默认必须隐藏，只有显式加 .open 才显示。
   这两层带 position:fixed; inset:0 且 z-index 4000/4500，若在窄屏下
   默认就是 block，会整屏盖住书库列表（桌面端是 static 所以不明显）。
   放在所有媒体查询之外并加 !important，确保任何视口下行为一致。 */
.br-settings-view:not(.open),
.br-portal-offline-reader:not(.open) { display: none !important; }
.br-settings-view.open,
.br-portal-offline-reader.open { display: block !important; }
/* 全屏设置页打开时，阅读器浮层按钮的 z-index 高达 99999，会压在设置内容之上；
   在设置页内部隐藏它们，返回阅读页后自动恢复。 */
html.br-settings-open #brLockFab,
html.br-settings-open #brEditFab,
html.br-settings-open .br-sync-badge { display: none !important; }

@media (min-width: 769px) {
    /* 宽屏（含从手机尺寸切回桌面尺寸）：隐藏底部导航与未打开的全屏层。
       上面所有 bottom 上移规则都包在 max-width:768px 内，此处不生效，
       #brLockFab / #brEditFab / .progress-info 等自动恢复各自原始的
       bottom:16px / 72px / 10px，无需 JS 干预。 */
    .br-mobile-nav,
    .br-settings-view:not(.open),
    .br-portal-offline-reader:not(.open) { display: none !important; }

    /* 宽屏用书库页顶部的按钮打开同一个独立设置页；打开时是全屏层而不是
       追加在书库下方的一段内容，避免设置页把书库挤走。 */
    .br-portal-settings-btn { display: inline-flex; }
    .br-settings-view.open,
    .br-portal-offline-reader.open {
        position: fixed; inset: 0; overflow-y: auto; display: block !important;
        background: var(--br-page-bg, #fafafa); color: var(--br-page-fg, #222);
    }
    .br-settings-view.open { z-index: 4000; }
    .br-portal-offline-reader.open {
        z-index: 4500;
        background: var(--reader-bg, var(--br-page-bg, #fff));
        color: var(--reader-text, var(--br-page-fg, #222));
    }
    .br-settings-view.open .br-settings-head {
        position: sticky; top: 0; z-index: 2; display: flex; align-items: center; gap: 12px;
        padding: 12px 16px; background: var(--br-card-bg, #fff);
        border-bottom: 1px solid var(--br-nav-border, #e2e4e8);
    }
    .br-settings-view.open .br-settings-head h2 { margin: 0; font-size: 18px; flex: 1; }
    .br-settings-view.open .br-settings-head button { min-width: 44px; min-height: 44px; border: 0; background: transparent; color: inherit; font-size: 16px; }
    .br-settings-view.open .br-settings-group { max-width: 720px; margin: 16px auto; padding: 14px; border-radius: 12px; background: var(--br-card-bg, #fff); }
    .br-settings-view.open .br-setting-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; min-height: 48px; }
    .br-settings-view.open .br-setting-row input[type=text],
    .br-settings-view.open .br-setting-row input[type=password],
    .br-settings-view.open .br-setting-row input[type=number] {
        flex: 1 1 200px; min-height: 40px; max-width: 220px; padding: 6px 10px; border-radius: 10px;
        border: 1px solid var(--br-nav-border, #ddd); background: var(--br-card-bg, #fff); color: inherit;
        outline: none;
    }
    .br-settings-view.open .br-setting-row input[type=number]:focus {
        border-color: var(--br-accent, #4f7cff); box-shadow: 0 0 0 3px var(--br-accent-soft, rgba(79,124,255,.10));
    }
    .br-settings-view.open .br-setting-actions { display: flex; flex-wrap: wrap; gap: 8px; }
    .br-settings-view.open .br-setting-actions button {
        min-height: 44px; padding: 0 14px; border-radius: 10px;
        border: 1px solid var(--br-nav-border, #ddd); background: var(--br-card-bg, #fff); color: inherit;
    }
    .br-portal-offline-reader.open .br-offline-body { max-width: 820px; margin: 0 auto; padding: 20px 16px 100px; line-height: 1.8; word-wrap: break-word; }
}
"""

# --------------------------------------------------------------------------- #
# 2. 手机端底部导航 + 独立设置页 DOM（注入到阅读器页面）
# --------------------------------------------------------------------------- #
MOBILE_HTML = r"""
<nav class="br-mobile-nav" id="brMobileNav" aria-label="移动端导航">
    <button type="button" data-br-nav="read" class="active"><span class="br-nav-icon">&#128214;</span><span data-br-label="read">阅读</span></button>
    <button type="button" data-br-nav="toc"><span class="br-nav-icon">&#9776;</span><span data-br-label="toc">目录</span></button>
    <button type="button" data-br-nav="search"><span class="br-nav-icon">&#128269;</span><span data-br-label="search">搜索</span></button>
    <button type="button" data-br-nav="library"><span class="br-nav-icon">&#128218;</span><span data-br-label="library">书库</span></button>
    <button type="button" data-br-nav="settings"><span class="br-nav-icon">&#9881;</span><span data-br-label="settings">设置</span></button>
</nav>

<section class="br-settings-view" id="brSettingsView" aria-label="设置">
    <div class="br-settings-head">
        <button type="button" id="brSettingsBack" aria-label="返回">&#8592;</button>
        <h2 data-br-label="settings">设置</h2>
        <span class="br-net-badge offline" id="brSettingsNet">离线</span>
    </div>

    <div class="br-settings-group">
        <h3 data-br-label="appearance">外观</h3>
        <div class="br-setting-row">
            <label for="brSetTheme" data-br-label="theme">主题</label>
            <select id="brSetTheme"></select>
        </div>
        <div class="br-setting-row">
            <label for="brSetFontSize" data-br-label="font_size">字号</label>
            <input type="range" id="brSetFontSize" min="12" max="32" step="1" value="18">
            <span class="br-value" id="brSetFontSizeValue">18</span>
        </div>
        <div class="br-setting-row">
            <label for="brSetLineHeight" data-br-label="line_height">行高</label>
            <input type="range" id="brSetLineHeight" min="12" max="28" step="1" value="18">
            <span class="br-value" id="brSetLineHeightValue">1.8</span>
        </div>
        <div class="br-setting-row">
            <label for="brSetWidth" data-br-label="page_width">页面宽度</label>
            <input type="range" id="brSetWidth" min="60" max="100" step="1" value="100">
            <span class="br-value" id="brSetWidthValue">100%</span>
        </div>
        <div class="br-setting-actions">
            <button type="button" id="brSetNight" data-br-label="night_mode">夜间模式</button>
            <button type="button" id="brSetFullWidth" data-br-label="full_width">宽屏阅读</button>
            <button type="button" id="brSetFocus" data-br-label="focus_mode">专注模式</button>
            <button type="button" id="brSetFontPanel" data-br-label="font_settings">字体设置</button>
        </div>
    </div>

    <div class="br-settings-group">
        <h3 data-br-label="reading">阅读</h3>
        <div class="br-setting-actions">
            <button type="button" id="brSetToc" data-br-label="toc">章节目录</button>
            <button type="button" id="brSetBookmarks" data-br-label="bookmarks">书签 / 笔记</button>
            <button type="button" id="brSetPagination" data-br-label="pagination">翻页设置</button>
            <button type="button" id="brSetPosition" data-br-label="jump">位置跳转</button>
            <button type="button" id="brSetAutoScroll" data-br-label="auto_scroll">自动滚动</button>
            <button type="button" id="brSetSpeech" data-br-label="speech">朗读</button>
            <button type="button" id="brSetDownload" data-br-label="download_txt" hidden>下载 TXT</button>
        </div>
    </div>

    <div class="br-settings-group">
        <h3 data-br-label="network">连接与同步</h3>
        <div class="br-setting-row">
            <label for="brSetBackend" data-br-label="backend">后端地址</label>
            <input type="text" id="brSetBackend" placeholder="http://192.168.1.10:54321" autocomplete="off">
        </div>
        <div class="br-setting-row">
            <label for="brSetSecret" data-br-label="api_key">接口密钥</label>
            <input type="password" id="brSetSecret" placeholder="" autocomplete="off">
        </div>
        <div class="br-setting-row">
            <label data-br-label="status">状态</label>
            <span class="br-net-badge offline" id="brNetBadge">离线</span>
        </div>
        <div class="br-setting-actions">
            <button type="button" class="primary" id="brSetSaveConn" data-br-label="save">保存并检测</button>
            <button type="button" id="brSetSync" data-br-label="sync_now">立即同步</button>
            <button type="button" id="brSetPortal" data-br-label="book_library">返回书库</button>
        </div>
        <p style="font-size:12px;opacity:.65;margin:10px 0 0" data-br-label="offline_hint">
            后端关闭后仍可继续阅读：正文已保存在本机，进度暂存本地，恢复连接后自动同步。
        </p>
    </div>
</section>
"""

# --------------------------------------------------------------------------- #
# 3. 注入阅读器页面的 JS
# --------------------------------------------------------------------------- #
# 说明：脚本在主 <script> 之后同步执行，顶层 let 变量（SAVE_PROGRESS_URL 等）
# 位于全局词法环境，可直接赋值；DOMContentLoaded 尚未触发，因此健康检查会用新地址。
SYNC_QUEUE_JS = r"""
/* P6.3–P6.7：离线待传队列（IndexedDB store `sync_queue`）。
   记录字段：book_key / payload / updated_at / version / status
   （另含 id / kind / retries / last_error 便于去重与重试）。
   同一 (kind, book_key) 只保留一条待传记录，重复离线保存递增 version；
   需要多条独立记录时可传 idKey（如逐词生词），book_key 字段仍保持书籍键。*/
(function () {
  'use strict';
  var DB_NAME = 'br_reader_sync', DB_VERSION = 1, STORE = 'sync_queue';
  var memory = {}, memoryOnly = false, flushing = null;

  function now() { return Date.now(); }
  function currentBookKey() {
    try {
      return String(window.__BR_ACTIVE_BOOK_KEY__ || window.__BR_BOOK_KEY__ ||
                    window.__BR_BOOK_ID__ || '');
    } catch (e) { return ''; }
  }
  function recordId(kind, key) {
    return String(kind || 'progress') + ':' + String(key || currentBookKey());
  }
  function clone(v) { try { return JSON.parse(JSON.stringify(v)); } catch (e) { return v; } }

  function openDB() {
    return new Promise(function (resolve) {
      if (memoryOnly || !window.indexedDB) { memoryOnly = true; resolve(null); return; }
      var req;
      try { req = window.indexedDB.open(DB_NAME, DB_VERSION); }
      catch (e) { memoryOnly = true; resolve(null); return; }
      req.onupgradeneeded = function () {
        var db = req.result;
        if (!db.objectStoreNames.contains(STORE)) {
          var os = db.createObjectStore(STORE, { keyPath: 'id' });
          os.createIndex('by_updated', 'updated_at');
          os.createIndex('by_status', 'status');
        }
      };
      req.onsuccess = function () { resolve(req.result); };
      req.onerror = function () { memoryOnly = true; resolve(null); };
      req.onblocked = function () { memoryOnly = true; resolve(null); };
    });
  }
  function withDB(fn) {
    return openDB().then(function (db) {
      return Promise.resolve().then(function () { return fn(db); }).then(
        function (r) { if (db) { try { db.close(); } catch (e) {} } return r; },
        function (e) { if (db) { try { db.close(); } catch (e) {} } throw e; }
      );
    });
  }
  function txDone(tx) {
    return new Promise(function (resolve) {
      tx.oncomplete = function () { resolve(true); };
      tx.onerror = function () { resolve(false); };
      tx.onabort = function () { resolve(false); };
    });
  }
  function getRaw(db, id) {
    if (!db) return Promise.resolve(memory[id] ? clone(memory[id]) : null);
    return new Promise(function (resolve) {
      var tx = db.transaction(STORE, 'readonly');
      var req = tx.objectStore(STORE).get(id), out = null;
      req.onsuccess = function () { out = req.result || null; };
      txDone(tx).then(function () { resolve(out); });
    });
  }
  function putRaw(db, rec) {
    if (!db) { memory[rec.id] = clone(rec); return Promise.resolve(clone(rec)); }
    return new Promise(function (resolve) {
      var tx = db.transaction(STORE, 'readwrite');
      tx.objectStore(STORE).put(rec);
      txDone(tx).then(function () { resolve(clone(rec)); });
    });
  }
  function deleteRaw(db, id) {
    if (!db) { delete memory[id]; return Promise.resolve(true); }
    return new Promise(function (resolve) {
      var tx = db.transaction(STORE, 'readwrite');
      tx.objectStore(STORE).delete(id);
      txDone(tx).then(function (ok) { resolve(ok); });
    });
  }
  function allRaw(db) {
    if (!db) return Promise.resolve(Object.keys(memory).map(function (k) { return clone(memory[k]); }));
    return new Promise(function (resolve) {
      var tx = db.transaction(STORE, 'readonly');
      var req = tx.objectStore(STORE).getAll(), out = [];
      req.onsuccess = function () { out = req.result || []; };
      txDone(tx).then(function () { resolve(out); });
    });
  }
  function clearRaw(db) {
    if (!db) { memory = {}; return Promise.resolve(true); }
    return new Promise(function (resolve) {
      var tx = db.transaction(STORE, 'readwrite');
      tx.objectStore(STORE).clear();
      txDone(tx).then(function (ok) { resolve(ok); });
    });
  }

  /* P6.7：idKey 可选，用于同一 (kind, book_key) 下保留多条独立记录（如逐词生词）。*/
  function enqueue(kind, key, payload, idKey) {
    var id = recordId(kind, idKey || key), k = String(key || currentBookKey());
    return withDB(function (db) {
      return getRaw(db, id).then(function (old) {
        var rec = {
          id: id, kind: String(kind || 'progress'), book_key: k,
          payload: clone(payload || {}), updated_at: now(),
          version: (old && Number(old.version) || 0) + 1,
          status: 'pending',
          retries: (old && Number(old.retries) || 0),
          last_error: ''
        };
        return putRaw(db, rec);
      });
    });
  }
  function enqueueRequest(kind, key, url, headers, data, method, idKey) {
    return enqueue(kind, key, {
      url: url, method: method || 'POST', headers: clone(headers || {}),
      body: JSON.stringify(data || {}), data: clone(data || {})
    }, idKey);
  }
  function list() { return withDB(allRaw); }
  function count() { return list().then(function (r) { return r.length; }); }
  function remove(id) { return withDB(function (db) { return deleteRaw(db, id); }); }
  function clear() { return withDB(clearRaw); }
  function markFailed(id, err) {
    return withDB(function (db) {
      return getRaw(db, id).then(function (rec) {
        if (!rec) return null;
        rec.status = 'pending';
        rec.retries = Number(rec.retries || 0) + 1;
        rec.last_error = String(err || 'send-failed').slice(0, 200);
        return putRaw(db, rec);
      });
    });
  }
  function postRecord(rec) {
    var p = (rec && rec.payload) || {};
    if (!p.url) return Promise.resolve(false);
    return fetch(p.url, {
      method: p.method || 'POST',
      headers: p.headers || { 'Content-Type': 'application/json' },
      body: p.body !== undefined ? p.body : JSON.stringify(p.data || {})
    }).then(function (r) { return !!r && r.ok; }).catch(function () { return false; });
  }
  function flush(sender) {
    if (flushing) return flushing;
    var send = sender || postRecord;
    flushing = list().then(function (items) {
      items.sort(function (a, b) { return (a.updated_at || 0) - (b.updated_at || 0); });
      var sent = 0, failed = 0;
      return items.reduce(function (chain, rec) {
        return chain.then(function () {
          return Promise.resolve().then(function () { return send(rec); })
            .then(function (ok) {
              if (ok) { sent += 1; return remove(rec.id); }
              failed += 1; return markFailed(rec.id, 'send-failed');
            })
            .catch(function (e) { failed += 1; return markFailed(rec.id, (e && e.message) || e); });
        });
      }, Promise.resolve()).then(function () {
        return count().then(function (remaining) {
          return { sent: sent, failed: failed, remaining: remaining };
        });
      });
    }).then(function (r) { flushing = null; return r; },
            function (e) {
              flushing = null;
              return { sent: 0, failed: 0, remaining: -1, error: String(e) };
            });
    return flushing;
  }

  function notify(msg) {
    window.__BR_SYNC_LAST_MESSAGE__ = String(msg || '');
    try {
      var el = document.createElement('div');
      el.id = 'brSyncQueueToast';
      el.textContent = msg;
      el.style.cssText = 'position:fixed;right:16px;bottom:16px;z-index:99999;padding:8px 14px;' +
                         'background:#333;color:#fff;border-radius:6px;font-size:13px;';
      document.body.appendChild(el);
      setTimeout(function () { if (el.parentNode) el.parentNode.removeChild(el); }, 2600);
    } catch (e) {}
  }

  /* P6.6：本地进度比服务端新时弹窗询问；ESC / 遮罩默认保留本地，不静默覆盖。*/
  function resolveProgressConflict(server, local) {
    var sTs = Number((server && (server.updated_at || server.timestamp)) || 0);
    var lTs = Number((local && (local.updated_at || local.timestamp)) || 0);
    /* 进度值一致时不算冲突，避免每次打开书都弹窗。*/
    var sProg = Number((server && server.progress) || 0);
    var lProg = Number((local && local.progress) || 0);
    if (!local || Math.abs(sProg - lProg) < 1e-9) return Promise.resolve('server');
    if (!(lTs > sTs)) return Promise.resolve('server');
    return new Promise(function (resolve) {
      var box = document.createElement('div');
      box.id = 'brProgressConflictDialog';
      box.setAttribute('data-choice', 'pending');
      box.style.cssText = 'position:fixed;inset:0;z-index:100000;background:rgba(0,0,0,.45);' +
                          'display:flex;align-items:center;justify-content:center;';
      var panel = document.createElement('div');
      panel.style.cssText = 'background:#fff;color:#222;border-radius:8px;padding:20px;max-width:420px;' +
                            'box-shadow:0 8px 30px rgba(0,0,0,.3);font:14px/1.6 sans-serif;';
      var text = document.createElement('div');
      text.textContent = '检测到本地进度比服务端更新，请选择要使用的进度（默认保留本地）：';
      panel.appendChild(text);
      var row = document.createElement('div');
      row.style.cssText = 'margin-top:16px;display:flex;gap:10px;justify-content:flex-end;';
      function done(choice) {
        box.setAttribute('data-choice', choice);
        window.__BR_SYNC_CONFLICT_OPEN__ = false;
        if (box.parentNode) box.parentNode.removeChild(box);
        resolve(choice);
      }
      var bLocal = document.createElement('button');
      bLocal.id = 'brConflictUseLocal'; bLocal.textContent = '使用本地';
      bLocal.onclick = function () { done('local'); };
      var bServer = document.createElement('button');
      bServer.id = 'brConflictUseServer'; bServer.textContent = '使用服务端';
      bServer.onclick = function () { done('server'); };
      row.appendChild(bLocal); row.appendChild(bServer);
      panel.appendChild(row); box.appendChild(panel);
      box.onclick = function (ev) { if (ev.target === box) done('local'); };
      document.addEventListener('keydown', function esc(ev) {
        if (ev.key === 'Escape') {
          document.removeEventListener('keydown', esc);
          done('local');
        }
      });
      document.body.appendChild(box);
      window.__BR_SYNC_CONFLICT_OPEN__ = true;
    });
  }

  /* P6.5：网络/后端状态由离线变在线时统一补传；已在线不重复 flush。*/
  function onReconnect(wasOnline, isOnline) {
    if (isOnline && !wasOnline) { return flush(); }
    return Promise.resolve(null);
  }

  window.BRSyncQueue = {
    DB_NAME: DB_NAME, DB_VERSION: DB_VERSION, STORE: STORE,
    get memoryOnly() { return memoryOnly; },
    enqueue: enqueue, enqueueRequest: enqueueRequest,
    list: list, count: count, remove: remove, clear: clear,
    markFailed: markFailed, postRecord: postRecord, flush: flush,
    notify: notify, onReconnect: onReconnect,
    resolveProgressConflict: resolveProgressConflict,
    currentBookKey: currentBookKey
  };
  window.addEventListener('online', function () { flush(); });
})();
"""

READER_WEB_JS = r"""
(function () {
    'use strict';
    var LABELS = __BR_LABELS__;
    var API_KEY_STORAGE = 'br_api_secret';
    var BACKEND_STORAGE = 'br_backend_override';
    var CACHE_DB = 'br_offline_books';
    var CACHE_STORE = 'books';

    function $(id) { return document.getElementById(id); }
    function safe(fn) { try { return fn(); } catch (e) { return null; } }
    function isHttp() { return location.protocol === 'http:' || location.protocol === 'https:'; }
    function compact() { return window.innerWidth <= 768; }

    /* ---------- 后端地址：HTTP 页面用 location.origin，file:// 用注入值 ---------- */
    function resolveBackend() {
        var override = safe(function () { return localStorage.getItem(BACKEND_STORAGE); });
        var base = override || (isHttp() ? location.origin : '');
        if (!base) { return null; }
        base = base.replace(/\/+$/, '');
        safe(function () {
            /* 主脚本的 let 变量位于全局词法环境，后续 script 可直接改写 */
            SAVE_PROGRESS_URL = base + '/save_progress';
            LOAD_PROGRESS_URL = base + '/load_progress';
            window.SAVE_PROGRESS_URL = SAVE_PROGRESS_URL;
            window.LOAD_PROGRESS_URL = LOAD_PROGRESS_URL;
            window.__BR_API_BASE__ = base;
        });
        return base;
    }
    var BACKEND = resolveBackend();

    function currentKey() {
        return safe(function () { return localStorage.getItem(API_KEY_STORAGE); }) || (typeof READER_SECRET !== 'undefined' ? READER_SECRET : '') || '';
    }
    function withKey(url) {
        var k = currentKey();
        if (!k) { return url; }
        return url + (url.indexOf('?') >= 0 ? '&' : '?') + 'key=' + encodeURIComponent(k);
    }

    /* ---------- 屏宽分类：驱动 CSS 与设置页显隐 ---------- */
    function syncViewportClass() {
        var root = document.documentElement;
        root.classList.toggle('br-compact', compact());
        root.classList.toggle('br-dark', safe(function () {
            return document.body && (document.body.classList.contains('dark-mode') || document.body.classList.contains('night-mode'));
        }) || false);
        if (!compact()) { closeSettings(); }
    }

    /* ---------- 在线 / 离线状态（同一页面内自动切换） ---------- */
    var netOnline = false;
    function paintNet() {
        var text = netOnline ? LABELS.online : LABELS.offline;
        ['brNetBadge', 'brSettingsNet'].forEach(function (id) {
            var el = $(id);
            if (!el) { return; }
            el.textContent = text;
            el.className = 'br-net-badge ' + (netOnline ? 'online' : 'offline');
        });
    }
    function checkNet() {
        if (!BACKEND) { netOnline = false; paintNet(); return; }
        var wasOnline = netOnline;
        var ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
        var timer = setTimeout(function () { if (ctrl) { ctrl.abort(); } }, 2500);
        fetch(BACKEND + '/health_check', ctrl ? { signal: ctrl.signal, cache: 'no-store' } : { cache: 'no-store' })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (d) { netOnline = !!(d && d.status === 'ok'); })
            .catch(function () { netOnline = false; })
            .finally(function () {
                clearTimeout(timer); paintNet();
                if (window.BRSyncQueue) { window.BRSyncQueue.onReconnect(wasOnline, netOnline); }
            });
    }

    /* ---------- 正文缓存到 IndexedDB（后端彻底关闭也能重开阅读） ---------- */
    function openCacheDB() {
        return new Promise(function (resolve, reject) {
            if (!window.indexedDB) { reject(new Error('no-idb')); return; }
            var req = indexedDB.open(CACHE_DB, 1);
            req.onupgradeneeded = function () {
                var db = req.result;
                if (!db.objectStoreNames.contains(CACHE_STORE)) { db.createObjectStore(CACHE_STORE, { keyPath: 'id' }); }
            };
            req.onsuccess = function () { resolve(req.result); };
            req.onerror = function () { reject(req.error); };
        });
    }
    /* 标题伪装（老板键 / 切标签）会把 document.title 改成“百度一下，你就知道”。
       beforeunload 时若两个监听器顺序不利，cacheCurrentBook 会把这个伪装标题当作书名
       持久化到 IndexedDB，导致本地书面板标题显示成“百度一下”。书名只从不受伪装影响的
       __BR_BOOK_ID__ / data-original-title 读取，绝不直接用 document.title。 */
    function stableBookTitle() {
        var t = '';
        try {
            /* __BR_BOOK_ID__ 是生成页面时写入的真实书名，不受任何标题伪装影响 */
            t = String(window.__BR_BOOK_ID__ || '');
            if (!t) {
                var el = document.querySelector('[data-original-title]');
                if (el) { t = el.getAttribute('data-original-title') || ''; }
            }
            if (!t) { t = String(window.__BR_BOOK_TITLE__ || ''); }
        } catch (e) {}
        t = String(t || '').replace(/\s*-\s*(浏览器阅读器|Browser Reader)\s*$/i, '').trim();
        /* 兜底：任何含“百度”伪装特征的标题都视为无效，退回可读占位 */
        if (!t || /百度一下|百度一下[,，]你就知道/.test(t)) { t = 'book'; }
        return t;
    }
    function cacheCurrentBook() {
        var el = $('content');
        if (!el || !el.innerHTML) { return; }
        var legacyId = safe(function () { return window.__BR_BOOK_ID__; }) || document.title || 'book';
        var bookKey = safe(function () {
            return window.__BR_BOOK_KEY__ || window.__BR_ACTIVE_BOOK_KEY__ || '';
        }) || '';
        try {
            if (!bookKey) { bookKey = new URLSearchParams(location.search).get('book') || ''; }
        } catch (e) {}
        /* 旧版阅读页可能只注入 path 而没有合法 book key：若把书名当 key 缓存，
           书库会拼出 /reader?book=<书名> 并被后端 404。宁可留空，按本地正文打开。 */
        if (!/^[0-9a-f]{20}$/i.test(String(bookKey).trim())) { bookKey = ''; }
        /* 新缓存用不可逆的 book key 作主键；旧缓存仍按 book_id / path 兼容读取。 */
        var id = bookKey || legacyId;
        var bookTitle = stableBookTitle();
        openCacheDB().then(function (db) {
            var tx = db.transaction(CACHE_STORE, 'readwrite');
            tx.objectStore(CACHE_STORE).put({
                id: String(id), book_key: String(bookKey), book_id: String(legacyId),
                title: bookTitle,
                html: el.innerHTML,
                path: safe(function () { return window.__BR_BOOK_FILE_PATH__; }) || '',
                savedAt: Date.now()
            });
            tx.oncomplete = function () { db.close(); };
        }).catch(function () {});
    }

    /* ---------- Service Worker：让 HTTP 页面在后端关闭后仍可打开 ---------- */
    function registerSW() {
        if (!isHttp() || !('serviceWorker' in navigator)) { return; }
        navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(function () {});
    }

    /* ---------- 手机端独立设置页 ---------- */
    function notifyShellSettings(active) {
        try {
            if (window.parent && window.parent !== window) {
                window.parent.postMessage({ source: 'br-reader', type: 'settings-view', active: !!active }, '*');
            }
        } catch (e) {}
    }
    function openSettings() {
        var v = $('brSettingsView');
        if (v) { v.classList.add('open'); }
        document.documentElement.classList.add('br-settings-open');
        notifyShellSettings(true);
        location.hash = 'settings';
        syncSettingsForm();
        checkNet();
    }
    function closeSettings() {
        var v = $('brSettingsView');
        if (v) { v.classList.remove('open'); }
        document.documentElement.classList.remove('br-settings-open');
        notifyShellSettings(false);
        if (location.hash === '#settings') {
            /* file:// 页面部分浏览器禁止 replaceState，失败时仅保留 hash，不影响阅读 */
            safe(function () { history.replaceState(null, '', location.pathname + location.search + '#read'); });
        }
    }
    function callGlobal(name, arg) {
        return safe(function () {
            /* 主脚本的函数声明位于全局对象上，直接取用即可，无需 eval */
            var fn = window[name];
            if (typeof fn === 'function') { fn(arg); return true; }
            return false;
        });
    }

    function currentSettingsObj() {
        return safe(function () { return currentSettings; }) || {};
    }
    function syncSettingsForm() {
        var s = currentSettingsObj();
        var themeSel = $('brSetTheme');
        if (themeSel && !themeSel.options.length) {
            var names = safe(function () { return Object.keys(themes || {}); }) || ['light', 'dark', 'sepia'];
            names.forEach(function (n) {
                var o = document.createElement('option'); o.value = n; o.textContent = n; themeSel.appendChild(o);
            });
        }
        if (themeSel && s.theme) { themeSel.value = s.theme; }
        var size = parseInt(s.font_size || 18, 10);
        var lh = parseFloat(s.line_height || 1.8);
        if ($('brSetFontSize')) { $('brSetFontSize').value = size; $('brSetFontSizeValue').textContent = String(size); }
        if ($('brSetLineHeight')) { $('brSetLineHeight').value = Math.round(lh * 10); $('brSetLineHeightValue').textContent = lh.toFixed(1); }
        if ($('brSetWidth')) { $('brSetWidth').value = parseInt(s.width_pct || 100, 10); $('brSetWidthValue').textContent = (s.width_pct || 100) + '%'; }
        if ($('brSetBackend')) { $('brSetBackend').value = BACKEND || ''; }
        if ($('brSetSecret')) { $('brSetSecret').value = currentKey(); }
    }
    function updateSetting(key, value) {
        safe(function () {
            if (typeof currentSettings === 'undefined') { return; }
            currentSettings[key] = value;
            if (typeof saveSettings === 'function') { saveSettings(); }
            if (typeof applySettings === 'function') { applySettings(currentSettings); }
        });
    }

    function bindSettings() {
        var back = $('brSettingsBack');
        if (back) { back.addEventListener('click', closeSettings); }

        var themeSel = $('brSetTheme');
        if (themeSel) {
            /* 键盘焦点移动到哪个主题就实时预览；确认 change 时才保存设置 */
            themeSel.addEventListener('input', function () {
                callGlobal('previewTheme', themeSel.value);
            });
            themeSel.addEventListener('change', function () {
                if (!callGlobal('changeTheme', themeSel.value)) { updateSetting('theme', themeSel.value); }
            });
        }
        var fs = $('brSetFontSize');
        if (fs) {
            fs.addEventListener('input', function () {
                $('brSetFontSizeValue').textContent = fs.value;
                /* updateSetting 已经调用 applySettings（内含翻页样式刷新）。
                   不要再调 changeFontSize(0)：它用 getComputedStyle 反推字号并
                   写回 currentSettings，字号被 CSS 锁定或浏览器做字体缩放时会
                   把刚设置的新值改回旧值。 */
                updateSetting('font_size', fs.value);
            });
        }
        var lh = $('brSetLineHeight');
        if (lh) {
            lh.addEventListener('input', function () {
                var v = (parseInt(lh.value, 10) / 10).toFixed(1);
                $('brSetLineHeightValue').textContent = v;
                updateSetting('line_height', v);
            });
        }
        var wd = $('brSetWidth');
        if (wd) {
            wd.addEventListener('input', function () {
                $('brSetWidthValue').textContent = wd.value + '%';
                updateSetting('width_pct', wd.value);
                safe(function () { document.body.style.maxWidth = wd.value + '%'; });
            });
        }
        var actions = {
            brSetNight: 'toggleNightMode', brSetFullWidth: 'toggleFullWidthReading',
            brSetFocus: 'toggleFocusMode', brSetFontPanel: 'toggleFontSettings',
            brSetToc: 'toggleTOC', brSetBookmarks: 'toggleNotesMode',
            brSetPagination: 'togglePaginationSettings', brSetPosition: 'togglePositionJump',
            brSetAutoScroll: 'toggleAutoScrollPanel', brSetSpeech: 'toggleSpeech',
            brSetSync: 'manualSync'
        };
        Object.keys(actions).forEach(function (id) {
            var btn = $(id);
            if (btn) { btn.addEventListener('click', function () { closeSettings(); callGlobal(actions[id]); }); }
        });
        /* 下载入口只在局域网阅读页出现（file:// 离线版没有 /download_book 服务） */
        var downloadBtn = $('brSetDownload');
        if (downloadBtn) {
            if (safe(function () { return window.__BR_LAN_DOWNLOAD__; })) { downloadBtn.hidden = false; }
            downloadBtn.addEventListener('click', function () { closeSettings(); callGlobal('downloadBookAsTxt'); });
        }
        var portal = $('brSetPortal');
        if (portal) { portal.addEventListener('click', function () { if (isHttp()) { location.href = withKey('/'); } }); }
        var saveConn = $('brSetSaveConn');
        if (saveConn) {
            saveConn.addEventListener('click', function () {
                var url = ($('brSetBackend').value || '').trim().replace(/\/+$/, '');
                safe(function () {
                    if (url) { localStorage.setItem(BACKEND_STORAGE, url); } else { localStorage.removeItem(BACKEND_STORAGE); }
                    localStorage.setItem(API_KEY_STORAGE, $('brSetSecret').value || '');
                });
                BACKEND = resolveBackend();
                checkNet();
            });
        }
    }

    function bindNav() {
        var nav = $('brMobileNav');
        if (!nav) { return; }
        nav.addEventListener('click', function (e) {
            var btn = e.target.closest ? e.target.closest('button[data-br-nav]') : null;
            if (!btn) { return; }
            var which = btn.getAttribute('data-br-nav');
            Array.prototype.forEach.call(nav.querySelectorAll('button'), function (b) { b.classList.remove('active'); });
            if (which !== 'settings') { btn.classList.add('active'); }
            closeSettings();
            if (which === 'settings') { openSettings(); return; }
            if (which === 'toc') { callGlobal('toggleTOC'); }
            else if (which === 'search') { callGlobal('toggleSearch'); }
            else if (which === 'library') {
                /* 局域网页面有专门的移动端书库入口；file:// 页面回退到页内书库弹窗 */
                if (isHttp()) { location.href = withKey('/'); }
                else { callGlobal('toggleBookLibrary'); }
            }
            else { safe(function () { window.scrollTo(0, 0); }); }
        });
    }

    function applyLabels() {
        Array.prototype.forEach.call(document.querySelectorAll('[data-br-label]'), function (el) {
            var k = el.getAttribute('data-br-label');
            if (LABELS[k]) { el.textContent = LABELS[k]; }
        });
    }

    function init() {
        document.body.classList.add('br-web');
        applyLabels();
        syncViewportClass();
        bindNav();
        bindSettings();
        paintNet();
        checkNet();
        setInterval(checkNet, 30000);
        window.addEventListener('resize', syncViewportClass);
        window.addEventListener('hashchange', function () {
            if (location.hash === '#settings') { openSettings(); } else { closeSettings(); }
        });
        if (location.hash === '#settings') { openSettings(); }
        setTimeout(cacheCurrentBook, 1200);
        window.addEventListener('beforeunload', cacheCurrentBook);
        registerSW();
        window.__BR_WEB__ = { backend: BACKEND, checkNet: checkNet, openSettings: openSettings, cacheCurrentBook: cacheCurrentBook };
    }

    if (document.readyState === 'loading') { document.addEventListener('DOMContentLoaded', init); } else { init(); }
})();
"""

# --------------------------------------------------------------------------- #
# 4. Service Worker
# --------------------------------------------------------------------------- #
# 缓存策略：
#  - 导航请求（/、/reader?...）：网络优先，失败回退缓存；保证后端在线时拿到最新，
#    后端关闭后依然能打开已访问过的页面。
#  - manifest / 图标 / 书单索引接口：网络优先，成功写缓存，失败回退缓存（P6.13）。
#  - /sw.js、/health_check、其余 /api/* 动态数据不缓存，避免离线误判与脏数据。
SERVICE_WORKER_JS = r"""
const CACHE = '__BR_CACHE_VERSION__';
/* P6.13：书库页 shell（/、manifest、图标）与书单索引接口 network-first + 离线回退；
   其余 /api/* 动态数据完全不拦截，保持纯 network-first。*/
const SHELL_PATHS = ['/manifest.webmanifest', '/icons/icon-192.png', '/icons/icon-512.png'];
const INDEX_PATH = '/api/portal/books/index';
/* ---- 旧缓存页面迁移 ----
   早期窄屏 CSS 把正文字号写成 `font-size: 17px !important`，且设置页滑块还会再调
   `changeFontSize(0)`（按 getComputedStyle 反推字号，配合 body 的 transition 会把
   刚设的字号写回旧值）。后端关闭时导航请求回退到缓存的旧 HTML，前端修复送不到
   这些页面。SW 更新（activate）时把这两处精确剔除并回写，离线打开的旧页面也
   随之恢复；离线回退时再做一次兜底。缓存名保持不变，避免删掉离线书籍。 */
const LEGACY_FONT_LOCK = /font-size\s*:\s*17px\s*!important\s*;\s*line-height\s*:\s*1\.8\s*!important\s*;/g;
const LEGACY_FONT_JS = /callGlobal\('changeFontSize',\s*0\);/g;
function stripLegacyFontLock(res) {
    if (!res || (res.headers.get('Content-Type') || '').indexOf('text/html') < 0) {
        return Promise.resolve(res);
    }
    return res.clone().text().then(function (text) {
        var fixed = text.replace(LEGACY_FONT_LOCK, '').replace(LEGACY_FONT_JS, '');
        if (fixed === text) { return res; }
        return new Response(fixed, {
            status: res.status, statusText: res.statusText,
            headers: { 'Content-Type': 'text/html; charset=utf-8' }
        });
    }).catch(function () { return res; });
}
function patchCachedPages() {
    return caches.open(CACHE).then(function (c) {
        return c.keys().then(function (keys) {
            return Promise.all(keys.map(function (req) {
                return c.match(req).then(function (res) {
                    if (!res) { return; }
                    return stripLegacyFontLock(res).then(function (fixed) {
                        if (fixed !== res) { return c.put(req, fixed); }
                    });
                });
            }));
        });
    }).catch(function () {});
}
/* 缓存键去掉 ?key=（密钥变化不应导致缓存失效），但保留 /reader 的书籍标识（每本书独立缓存）。
   新链接用 ?book=<公开标识>，旧链接 ?path=<物理路径> 仍可缓存，避免老书签失效。 */
function cacheKey(raw) {
    var u = new URL(raw);
    var k = u.origin + u.pathname;
    if (u.pathname === '/reader') {
        var id = u.searchParams.get('book') || u.searchParams.get('path') || '';
        k += '?id=' + encodeURIComponent(id);
    } else if (u.pathname === '/' &&
               (u.searchParams.get('view') === 'reader' || u.searchParams.get('book') || u.searchParams.get('src'))) {
        /* App Shell 的阅读路由挂在 / 上；必须把 view/book/src 纳入缓存键，
           否则离线回退会把 /?view=reader&book=... 误命中书库首页缓存。 */
        var view = u.searchParams.get('view') || '';
        var id = u.searchParams.get('book') || u.searchParams.get('path') || '';
        var src = u.searchParams.get('src') || '';
        k += '?view=' + encodeURIComponent(view) +
             '&id=' + encodeURIComponent(id) +
             '&src=' + encodeURIComponent(src);
    }
    return k;
}
/* gzip 响应在 fetch() 后已被浏览器解码，缓存时去掉 Content-Encoding/Length，
   避免离线命中缓存时再次按 gzip 解码导致乱码。 */
function cacheableResponse(res) {
    var headers = new Headers(res.headers);
    headers.delete('Content-Encoding');
    headers.delete('Content-Length');
    return res.clone().text().then(function (text) {
        return new Response(text, {
            status: res.status, statusText: res.statusText, headers: headers
        });
    });
}
/* P6.13：PNG 图标是二进制，不能用 .text() 复制，否则会损坏图片。*/
function cacheableBinaryResponse(res) {
    var headers = new Headers(res.headers);
    headers.delete('Content-Encoding');
    headers.delete('Content-Length');
    return res.clone().arrayBuffer().then(function (buf) {
        return new Response(buf, {
            status: res.status, statusText: res.statusText, headers: headers
        });
    });
}
/* P6.13：network-first 单一入口：成功且 2xx 时写缓存，网络失败时回退缓存/兜底响应。
   只在 fetch 成功时缓存，避免 install 预缓存把 401 页面写进缓存。*/
function putCache(key, res, binary) {
    if (!res || !res.ok) { return; }
    (binary ? cacheableBinaryResponse(res) : cacheableResponse(res))
        .then(function (copy) {
            return caches.open(CACHE).then(function (c) { return c.put(key, copy); });
        }).catch(function () {});
}
function networkFirst(key, req, binary, fallback) {
    return fetch(req).then(function (res) {
        putCache(key, res, binary);
        return res;
    }).catch(function () {
        return caches.match(key).then(function (hit) { return hit || fallback; });
    });
}
/* 导航请求失败重试复用同一「成功才写缓存」语义，避免重试污染离线缓存。*/
function fetchAndCachePage(key, req) {
    return fetch(req).then(function (res) {
        putCache(key, res, false);
        return res;
    });
}
/* 不做 install 预缓存：配置了接口密钥时匿名请求 '/' 会拿到 401 页面并污染缓存 */
self.addEventListener('install', function (e) { self.skipWaiting(); });
self.addEventListener('activate', function (e) {
    e.waitUntil(caches.keys().then(function (keys) {
        return Promise.all(keys.filter(function (k) { return k !== CACHE; }).map(function (k) { return caches.delete(k); }));
    }).then(patchCachedPages).then(function () { return self.clients.claim(); }));
});
self.addEventListener('fetch', function (e) {
    var req = e.request;
    if (req.method !== 'GET') { return; }
    var url = new URL(req.url);
    if (url.origin !== self.location.origin) { return; }
    if (url.pathname === '/sw.js' || url.pathname === '/health_check') { return; }
    /* 书籍下载必须每次回源，不能被离线缓存污染 */
    if (url.pathname === '/download_book') { return; }
    /* P6.13：书单索引是「精简全量书单」，可缓存供断网展示；其余 /api/* 不拦截。*/
    if (url.pathname === INDEX_PATH) {
        e.respondWith(networkFirst(cacheKey(req.url), req, false, new Response(
            '{"success":false,"items":[]}',
            { status: 503, headers: { 'Content-Type': 'application/json' } }
        )));
        return;
    }
    if (url.pathname.indexOf('/api/') === 0) { return; }
    /* P6.13：manifest 与图标静态资源 network-first + 离线回退（图标按二进制复制）。*/
    if (SHELL_PATHS.indexOf(url.pathname) >= 0) {
        var binary = url.pathname.indexOf('/icons/') === 0;
        e.respondWith(networkFirst(cacheKey(req.url), req, binary,
                                   new Response('', { status: 503 })));
        return;
    }

    if (req.mode === 'navigate' || url.pathname === '/' || url.pathname === '/reader') {
        var key = cacheKey(req.url);
        var readerNav = url.pathname === '/reader' ||
                        url.searchParams.get('view') === 'reader' ||
                        !!url.searchParams.get('book');
        e.respondWith(
            fetchAndCachePage(key, req).catch(function () {
                /* 静默去重等重 IO 期间可能出现瞬时 fetch 失败；短暂重试一次，
                   避免把一次网络抖动直接降级成离线缓存路由。 */
                return new Promise(function (resolve) { setTimeout(resolve, 200); })
                    .then(function () { return fetchAndCachePage(key, req); })
                    .catch(function () {
                        return caches.match(key).then(function (hit) {
                            if (hit) { return stripLegacyFontLock(hit); }
                            if (readerNav) {
                                return new Response(
                                    '<!doctype html><meta charset="utf-8"><p style="font:16px/1.8 sans-serif;padding:24px">阅读页暂时无法加载，请在后端恢复后重试。</p><p style="padding:0 24px"><a href="' + req.url + '">重新打开</a></p>',
                                    { status: 503, headers: { 'Content-Type': 'text/html; charset=utf-8' } }
                                );
                            }
                            return caches.match(new URL('/', self.location.origin).href).then(stripLegacyFontLock);
                        }).then(function (res) {
                            return res || new Response(
                                '<!doctype html><meta charset="utf-8"><p style="font:16px/1.8 sans-serif;padding:24px">后端未运行，且本机没有该页面的离线缓存。可在书库页「离线」中打开已缓存的书籍。</p>',
                                { status: 503, headers: { 'Content-Type': 'text/html; charset=utf-8' } }
                            );
                        });
                    });
            })
        );
        return;
    }
    e.respondWith(caches.match(req).then(function (hit) { return hit || fetch(req); }));
});
"""


# P6.14：SW 缓存版本由静态资源内容哈希生成，不再手工维护 br-reader-vXX。
# 模板里的 __BR_CACHE_VERSION__ 由 render_service_worker_js() 注入；
# 任何 CSS / JS / 文案 / 图标变化都会让新 SW 在 activate 时清掉旧缓存。
@lru_cache(maxsize=1)
def service_worker_cache_version() -> str:
    """对本模块注入的全部前端静态资源取 SHA256，返回稳定的短版本号。"""
    import hashlib
    h = hashlib.sha256()
    resources = (
        RESPONSIVE_CSS, MOBILE_HTML, SYNC_QUEUE_JS, READER_WEB_JS,
        STARTUP_GATE_CSS, STARTUP_GATE_HTML, STARTUP_GATE_JS,
        PORTAL_CSS, SCROLL_NAV_CSS, SCROLL_NAV_HTML, SCROLL_NAV_JS,
        APP_RUNTIME_JS, DATA_SOURCE_JS, APP_SHELL_CSS, APP_ROUTER_JS,
        TITLE_GUARD_JS, _PORTAL_TEMPLATE, CATEGORY_CLASSIFIER_JS, _PORTAL_JS,
        SERVICE_WORKER_JS,
        json.dumps(LABELS, ensure_ascii=False, sort_keys=True),
        json.dumps(pwa_manifest_icons(), sort_keys=True),
    )
    for text in resources:
        h.update(text.encode("utf-8", "surrogatepass"))
        h.update(b"\0")
    for size in PWA_ICON_SIZES:
        h.update(pwa_icon_png(size))
    return "br-reader-v" + h.hexdigest()[:12]


def render_service_worker_js() -> str:
    """返回可直接下发的 Service Worker 脚本（含内容哈希缓存版本）。"""
    return SERVICE_WORKER_JS.replace("__BR_CACHE_VERSION__", service_worker_cache_version())


# --------------------------------------------------------------------------- #
# 5. 文案（前端内联，避免新增后端翻译接口）
# --------------------------------------------------------------------------- #
LABELS: Dict[str, Dict[str, str]] = {
    "zh_CN": {
        "read": "阅读", "toc": "目录", "search": "搜索", "library": "书库", "settings": "设置",
        "appearance": "外观", "reading": "阅读", "network": "连接与同步",
        "theme": "主题", "font_size": "字号", "line_height": "行高", "page_width": "页面宽度",
        "night_mode": "夜间模式", "full_width": "宽屏阅读", "focus_mode": "专注模式",
        "font_settings": "字体设置", "bookmarks": "书签 / 笔记", "pagination": "翻页设置",
        "jump": "位置跳转", "auto_scroll": "自动滚动", "speech": "朗读",
        "backend": "后端地址", "api_key": "接口密钥", "status": "状态",
        "save": "保存并检测", "sync_now": "立即同步", "book_library": "返回书库",
        "download_txt": "下载 TXT", "downloading": "正在生成 TXT…",
        "download_done": "TXT 已开始下载", "download_failed": "下载失败",
        "offline_hint": "后端关闭后仍可继续阅读：正文已保存在本机，进度暂存本地，恢复连接后自动同步。",
        "online": "在线", "offline": "离线",
        "portal_title": "书库", "portal_search": "搜索书名 / 作者",
        "portal_tagline": "随时读，随身带", "portal_count": "共 %d 本", "portal_found": "找到 %d 本",
        "portal_page": "第 %d / %d 页", "portal_page_label": "分页",
        "portal_prev": "上一页", "portal_next": "下一页",
        "portal_jump": "跳至", "portal_jump_go": "跳转", "portal_jump_invalid": "请输入 1–%d 之间的页码",
        "portal_author_filter": "按作者筛选", "portal_author_clear": "清除作者筛选", "portal_author_tip": "点击筛选该作者全部书籍",
        "portal_refresh": "刷新", "portal_upload": "上传书籍", "portal_empty": "暂无书籍", "portal_no_match": "没有找到匹配的书籍",
        "portal_history": "阅读历史", "portal_local_books": "本地书籍", "portal_network_books": "网络书籍",
        "portal_filter": "筛选", "portal_filter_title": "书库筛选", "portal_filter_desc": "分类可多选（命中任一）；其他条件并行组合；留空表示不限制",
        "portal_filter_categories": "题材分类（可多选）", "portal_no_category": "无分类",
        "portal_filter_author": "作者", "portal_filter_tags": "标签", "portal_filter_file": "文件情况", "portal_filter_pinyin": "拼音",
        "portal_filter_any": "不限", "portal_filter_no": "无", "portal_filter_has": "有",
        "portal_filter_size": "文件大小（MB）", "portal_filter_min": "最小值", "portal_filter_max": "最大值", "portal_filter_added": "入库时间",
        "portal_filter_title_len": "书名字数（字）",
        "portal_filter_apply": "应用", "portal_filter_reset": "重置",
        "portal_sort": "排序", "portal_group": "分组", "portal_smart_select": "选择书单",
        "portal_smart_save": "保存书单", "portal_smart_apply": "应用书单", "portal_smart_delete": "删除书单",
        "portal_smart_name": "书单名称", "portal_smart_saved": "已保存书单", "portal_smart_deleted": "已删除书单",
        "portal_group_failed": "分组加载失败", "portal_ungrouped": "未分组",
        "portal_unknown_author": "未知作者", "portal_no_tags": "无标签",
        "portal_sort_default": "默认顺序", "portal_sort_title": "书名", "portal_sort_author": "作者",
        "portal_sort_add_date": "入库时间", "portal_sort_file_size": "文件大小", "portal_sort_pinyin": "拼音",
        "portal_sort_format": "格式", "portal_sort_recent": "最近阅读", "portal_sort_progress": "阅读进度",
        "portal_group_none": "不分组", "portal_group_category": "按分类",
        "portal_group_author": "按作者", "portal_group_tags": "按标签",
        "portal_recent_title": "继续阅读", "portal_recent_view_all": "查看全部",
        "portal_stats": "统计", "portal_stats_title": "书库统计与健康",
        "portal_stats_total": "总藏书", "portal_stats_categories": "分类数", "portal_stats_authors": "作者数",
        "portal_stats_size": "总大小（MB）", "portal_stats_progressing": "有进度的书",
        "portal_stats_missing": "文件缺失", "portal_stats_duplicates": "疑似重复",
        "portal_stats_missing_hint": "文件缺失：", "portal_stats_duplicate_hint": "疑似重复：",
        "portal_stats_none": "未发现异常", "portal_stats_failed": "统计加载失败",
        "portal_dup_title": "疑似重复 · 人工排查",
        "portal_dup_desc": "按归一化书名分组；勾选后删除将移入回收站（含物理文件），可在 Python 端回收站恢复。",
        "portal_dup_groups": "分组", "portal_dup_selected": "已选", "portal_dup_delete": "删除选中（移入回收站）",
        "portal_dup_del_file": "同时把物理文件移入回收站",
        "portal_dup_preview": "预览更多", "portal_dup_read": "阅读全书",
        "portal_dup_edit": "编辑", "portal_dup_edit_browser": "浏览器编辑",
        "portal_dup_edit_system": "编辑器编辑",
        "portal_dup_review": "点击人工排查", "portal_dup_deleted": "已移入回收站",
        "portal_dup_confirm": "确定将选中的 {n} 本书移入回收站吗？",
        "portal_dup_no_preview": "无法读取预览内容", "portal_dup_preview_more": "（仅显示前 {n} 字）",
        "portal_backup_export": "导出备份", "portal_backup_import": "恢复备份", "portal_undo_delete": "撤销删除",
        "portal_backup_exported": "已导出备份", "portal_backup_imported": "已恢复备份",
        "portal_backup_invalid": "备份文件无效", "portal_backup_failed": "备份失败",
        "portal_undo_none": "没有可撤销的删除", "portal_undo_done": "已撤销删除",
        "portal_undo_hint": "（可点“撤销删除”恢复）",
        "sync_to_backend": "同步到后端", "synced": "已同步", "history_empty": "暂无阅读历史", "local_empty": "本地书库暂无书籍",
        "upload_ok": "上传成功", "upload_failed": "上传失败", "offline_upload_text_only": "离线版目前仅支持上传 TXT/MD 文本文件",
        "binary_local_hint": "该格式暂不支持浏览器内直接阅读，请先同步到后端。",
        "portal_offline_books": "离线书籍", "portal_online_books": "书库",
        "portal_offline_tip": "后端已关闭，显示本机缓存", "portal_online_tip": "已连接后端",
        "portal_no_offline": "还没有离线缓存的书籍，请在线打开一次",
        "portal_settings": "设置", "portal_back": "返回",
        "portal_auto_refresh": "书库自动刷新间隔（分钟）",
        "portal_auto_refresh_hint": "默认 30 分钟，修改后立即生效；仅保存在本浏览器，不同步到服务端。",
        "portal_refresh_saved": "已设置自动刷新间隔",
        "portal_clear_cache": "清除离线缓存", "portal_cleared": "已清除",
        "portal_open_failed": "打开失败，请检查后端与密钥",
        "portal_loading": "正在打开书籍",
        "portal_last_read": "上次在 %s 读到 %d%%", "portal_unknown_device": "其他设备",
        "portal_export_notes": "导出笔记", "portal_export_notes_md": "导出笔记 MD",
        "portal_import_notes": "导入笔记", "portal_notes_imported": "导入完成，新增",
        "portal_notes_failed": "笔记操作失败",
        "portal_confirm_delete_history": "确定删除选中的阅读历史？",
        "portal_confirm_clear_history": "确定清除全部阅读历史？此操作不可恢复。",
        "portal_manage_local": "管理", "portal_select_all": "全选", "portal_delete_selected": "删除选中",
        "portal_delete_all": "全部清除", "portal_cancel": "取消", "portal_select_first": "请先选择书籍",
        "portal_confirm_delete_selected": "确定删除选中的书籍？此操作不可恢复。",
        "portal_confirm_delete_all": "确定清除全部本地书籍？此操作不可恢复。",
    },
    "en_US": {
        "read": "Read", "toc": "Contents", "search": "Search", "library": "Library", "settings": "Settings",
        "appearance": "Appearance", "reading": "Reading", "network": "Connection & Sync",
        "theme": "Theme", "font_size": "Font size", "line_height": "Line height", "page_width": "Page width",
        "night_mode": "Night mode", "full_width": "Full width", "focus_mode": "Focus mode",
        "font_settings": "Font settings", "bookmarks": "Bookmarks / Notes", "pagination": "Page turn",
        "jump": "Jump to position", "auto_scroll": "Auto scroll", "speech": "Read aloud",
        "backend": "Backend URL", "api_key": "API key", "status": "Status",
        "save": "Save & check", "sync_now": "Sync now", "book_library": "Back to library",
        "download_txt": "Download TXT", "downloading": "Preparing TXT…",
        "download_done": "TXT download started", "download_failed": "Download failed",
        "offline_hint": "You can keep reading when the backend is down: content is cached on this device and progress is stored locally until the connection returns.",
        "online": "Online", "offline": "Offline",
        "portal_title": "Library", "portal_search": "Search title / author",
        "portal_tagline": "Books, anywhere", "portal_count": "%d books", "portal_found": "%d found",
        "portal_page": "Page %d / %d", "portal_page_label": "Pagination",
        "portal_prev": "Previous page", "portal_next": "Next page",
        "portal_jump": "Go to", "portal_jump_go": "Go", "portal_jump_invalid": "Enter a page between 1 and %d",
        "portal_author_filter": "Author filter", "portal_author_clear": "Clear author filter", "portal_author_tip": "Click to show all books by this author",
        "portal_refresh": "Refresh", "portal_upload": "Upload", "portal_empty": "No books", "portal_no_match": "No matching books",
        "portal_history": "History", "portal_local_books": "Local", "portal_network_books": "Network",
        "portal_filter": "Filter", "portal_filter_title": "Library Filter", "portal_filter_desc": "Categories allow multi-select (match any); other conditions combine (AND); leave empty to skip",
        "portal_filter_categories": "Categories (multi-select)", "portal_no_category": "No Category",
        "portal_filter_author": "Author", "portal_filter_tags": "Tags", "portal_filter_file": "File", "portal_filter_pinyin": "Pinyin",
        "portal_filter_any": "Any", "portal_filter_no": "No", "portal_filter_has": "Has",
        "portal_filter_size": "File size (MB)", "portal_filter_min": "Min", "portal_filter_max": "Max", "portal_filter_added": "Added date",
        "portal_filter_title_len": "Title length (chars)",
        "portal_filter_apply": "Apply", "portal_filter_reset": "Reset",
        "portal_sort": "Sort", "portal_group": "Group", "portal_smart_select": "Saved lists",
        "portal_smart_save": "Save list", "portal_smart_apply": "Apply list", "portal_smart_delete": "Delete list",
        "portal_smart_name": "List name", "portal_smart_saved": "List saved", "portal_smart_deleted": "List deleted",
        "portal_group_failed": "Failed to load groups", "portal_ungrouped": "Ungrouped",
        "portal_unknown_author": "Unknown author", "portal_no_tags": "No tags",
        "portal_sort_default": "Default order", "portal_sort_title": "Title", "portal_sort_author": "Author",
        "portal_sort_add_date": "Date added", "portal_sort_file_size": "File size", "portal_sort_pinyin": "Pinyin",
        "portal_sort_format": "Format", "portal_sort_recent": "Recently read", "portal_sort_progress": "Reading progress",
        "portal_group_none": "No grouping", "portal_group_category": "By category",
        "portal_group_author": "By author", "portal_group_tags": "By tags",
        "portal_recent_title": "Continue reading", "portal_recent_view_all": "View all",
        "portal_stats": "Stats", "portal_stats_title": "Library stats & health",
        "portal_stats_total": "Total books", "portal_stats_categories": "Categories", "portal_stats_authors": "Authors",
        "portal_stats_size": "Total size (MB)", "portal_stats_progressing": "Books with progress",
        "portal_stats_missing": "Missing files", "portal_stats_duplicates": "Possible duplicates",
        "portal_stats_missing_hint": "Missing files: ", "portal_stats_duplicate_hint": "Possible duplicates: ",
        "portal_stats_none": "No issues found", "portal_stats_failed": "Failed to load stats",
        "portal_dup_title": "Possible duplicates · Manual review",
        "portal_dup_desc": "Grouped by normalized title; selected books move to the recycle bin (including files), recoverable from Python recycle bin.",
        "portal_dup_groups": "groups", "portal_dup_selected": "selected", "portal_dup_delete": "Delete selected (to recycle bin)",
        "portal_dup_del_file": "Also move physical files to recycle bin",
        "portal_dup_preview": "More preview", "portal_dup_read": "Read book",
        "portal_dup_edit": "Edit", "portal_dup_edit_browser": "Browser edit",
        "portal_dup_edit_system": "Desktop edit",
        "portal_dup_review": "Open manual review", "portal_dup_deleted": "Moved to recycle bin",
        "portal_dup_confirm": "Move {n} selected book(s) to the recycle bin?",
        "portal_dup_no_preview": "Preview unavailable", "portal_dup_preview_more": "(showing first {n} chars)",
        "portal_backup_export": "Export backup", "portal_backup_import": "Restore backup", "portal_undo_delete": "Undo delete",
        "portal_backup_exported": "Backup exported", "portal_backup_imported": "Backup restored",
        "portal_backup_invalid": "Invalid backup file", "portal_backup_failed": "Backup failed",
        "portal_undo_none": "Nothing to undo", "portal_undo_done": "Delete undone",
        "portal_undo_hint": " (click Undo delete to restore)",
        "sync_to_backend": "Sync to server", "synced": "Synced", "history_empty": "No reading history", "local_empty": "No local books",
        "upload_ok": "Uploaded", "upload_failed": "Upload failed", "offline_upload_text_only": "Offline mode supports TXT/MD text files only",
        "binary_local_hint": "This format cannot be read directly in the browser yet. Please sync it to the server first.",
        "portal_offline_books": "Offline", "portal_online_books": "Library",
        "portal_offline_tip": "Backend offline, showing local cache", "portal_online_tip": "Connected to backend",
        "portal_no_offline": "No cached books yet — open one while online",
        "portal_settings": "Settings", "portal_back": "Back",
        "portal_auto_refresh": "Library auto-refresh (minutes)",
        "portal_auto_refresh_hint": "Default 30 minutes; takes effect immediately. Saved in this browser only, never synced to the server.",
        "portal_refresh_saved": "Auto-refresh interval saved",
        "portal_clear_cache": "Clear offline cache", "portal_cleared": "Cleared",
        "portal_open_failed": "Failed to open, check backend and API key",
        "portal_loading": "Opening book",
        "portal_last_read": "Last read on %s at %d%%", "portal_unknown_device": "another device",
        "portal_export_notes": "Export notes", "portal_export_notes_md": "Export notes MD",
        "portal_import_notes": "Import notes", "portal_notes_imported": "Imported, added",
        "portal_notes_failed": "Notes operation failed",
        "portal_confirm_delete_history": "Delete selected reading history?",
        "portal_confirm_clear_history": "Clear all reading history? This cannot be undone.",
        "portal_manage_local": "Manage", "portal_select_all": "Select all", "portal_delete_selected": "Delete selected",
        "portal_delete_all": "Clear all", "portal_cancel": "Cancel", "portal_select_first": "Select books first",
        "portal_confirm_delete_selected": "Delete selected books? This cannot be undone.",
        "portal_confirm_delete_all": "Clear all local books? This cannot be undone.",
    },
}


def _js_json(value: Any) -> str:
    """生成可安全内嵌到 <script> 的 JSON 字面量。

    转义 ``<`` / ``>`` / ``&``，避免密钥或文案里出现 ``</script>`` 时截断脚本。
    """
    return (json.dumps(value, ensure_ascii=False)
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("&", "\\u0026"))


def get_labels(locale: Optional[str] = None) -> Dict[str, str]:
    """返回指定语言的前端文案（未知语言回退中文）。"""
    try:
        if not locale:
            from src.locales.i18n_manager import get_global_i18n
            locale = get_global_i18n().current_locale
    except Exception:
        locale = "zh_CN"
    return LABELS.get(locale or "zh_CN", LABELS["zh_CN"])


def render_reader_web_js(locale: Optional[str] = None) -> str:
    """把文案注入阅读器 Web JS；前置 P6.3 离线待传队列，确保所有阅读页共用一份实现。"""
    return SYNC_QUEUE_JS + "\n" + READER_WEB_JS.replace("__BR_LABELS__", _js_json(get_labels(locale)))


# --------------------------------------------------------------------------- #
# 浏览器阅读器「开屏密码」门禁（离线 file:// 页 / 局域网书库入口页共用）
# --------------------------------------------------------------------------- #
# 密码在「平台设置中心」设置，后端只把 SHA-256 摘要注入页面，页面内不含明文；
# 校验完全在前端完成，因此离线版与局域网版行为一致，且不依赖 crypto.subtle
# （局域网 http:// 并非安全上下文，crypto.subtle 不可用，故自带纯 JS SHA-256）。
def startup_password_hash(password: str) -> str:
    """返回开屏密码的 SHA-256 十六进制摘要，用于注入页面做前端校验。

    未设置密码时返回空串：页面据此提示「尚未在设置中心设置开屏密码」，
    避免用空串摘要把用户挡在门外却给出「密码错误」的误导信息。
    """
    import hashlib
    pwd = password or ""
    if not pwd:
        return ""
    return hashlib.sha256(pwd.encode("utf-8")).hexdigest()


def render_startup_gate_early_js(enabled: bool, password_hash: str = "") -> str:
    """生成放在 <head> 中最先执行的脚本：注入开关/摘要并立即隐藏正文，避免闪现。"""
    return (
        '<script>\n'
        '(function(){\n'
        '  try {\n'
        '    window.__BR_STARTUP_PASSWORD_ENABLED__ = ' + ('true' if enabled else 'false') + ';\n'
        '    window.__BR_STARTUP_PASSWORD_HASH__ = ' + _js_json(password_hash or "") + ';\n'
        '    function brUnlockedHash(){ var exp=window.__BR_STARTUP_PASSWORD_HASH__||""; if(!exp) return false;\n'
        '      try { var parts=document.cookie.split(";"), name="br_startup_unlocked_hash="; for(var i=0;i<parts.length;i++){ var p=parts[i].trim(); if(p.indexOf(name)===0 && decodeURIComponent(p.slice(name.length))===exp) return true; } } catch(e){}\n'
        '      try { if (localStorage.getItem("br_startup_unlocked_hash")===exp) return true; } catch(e){}\n'
        '      return false; }\n'
        '    var unlocked = brUnlockedHash();\n'
        '    if (window.__BR_STARTUP_PASSWORD_ENABLED__ && !unlocked) {\n'
        '      document.documentElement.classList.add("br-startup-locked");\n'
        '    }\n'
        '  } catch(e) {}\n'
        '})();\n'
        '</script>\n'
    )


STARTUP_GATE_CSS = r"""
/* === 浏览器阅读器开屏密码门禁 === */
html.br-startup-locked, html.br-startup-locked body { overflow: hidden !important; }
html.br-startup-locked #content,
html.br-startup-locked #portalRoot,
html.br-startup-locked .br-portal { visibility: hidden !important; }
html.br-startup-locked #brLockFab,
html.br-startup-locked #brEditFab,
html.br-startup-locked .br-sync-badge { display: none !important; }
#brStartupGate {
  position: fixed; inset: 0; z-index: 2147483647 !important; display: none;
  align-items: center; justify-content: center;
  background: #0d0f14; color: #e8eaf0;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
}
html.br-startup-locked #brStartupGate { display: flex !important; }
#brStartupGate .br-startup-card {
  width: 90%; max-width: 380px; display: flex; flex-direction: column; align-items: center; gap: 14px;
}
#brStartupGate .br-startup-icon { font-size: 44px; line-height: 1; }
#brStartupGate .br-startup-title { font-size: 19px; font-weight: 600; }
#brStartupGate .br-startup-hint { font-size: 13px; opacity: 0.6; text-align: center; line-height: 1.7; }
#brStartupGate .br-pwd-row { position: relative; display: flex; align-items: center; width: 100%; }
#brStartupGate input.br-startup-pwd {
  width: 100%; box-sizing: border-box; padding: 12px 44px 12px 16px; font-size: 16px;
  border-radius: 10px; border: 1px solid #2a2f3a; background: #161a22; color: #e8eaf0;
  outline: none; text-align: center; font-family: inherit;
}
#brStartupGate input.br-startup-pwd:focus { border-color: #4facfe; }
#brStartupGate .br-startup-eye {
  position: absolute; right: 8px; top: 50%; transform: translateY(-50%);
  display: flex; align-items: center; justify-content: center;
  width: 34px; height: 34px; padding: 0; border: none; background: transparent;
  color: #8a93a6; cursor: pointer; border-radius: 8px;
}
#brStartupGate .br-startup-eye:hover { color: #4facfe; background: rgba(255,255,255,0.06); }
#brStartupGate .br-startup-eye svg { display: block; }
#brStartupGate .br-startup-eye .br-startup-eye-off { display: none; }
#brStartupGate .br-startup-eye.br-startup-eye-on .br-startup-eye-open { display: none; }
#brStartupGate .br-startup-eye.br-startup-eye-on .br-startup-eye-off { display: block; }
#brStartupGate .br-startup-btn {
  width: 100%; padding: 12px; font-size: 16px; border: none; border-radius: 10px;
  cursor: pointer; background: #4facfe; color: #fff; font-weight: 600; font-family: inherit;
}
#brStartupGate .br-startup-btn:hover { background: #3a9fe8; }
#brStartupGate .br-startup-msg { font-size: 13px; min-height: 18px; color: #ff6b6b; }
"""

STARTUP_GATE_HTML = r"""
<!-- 浏览器阅读器开屏密码验证 -->
<div id="brStartupGate">
  <div class="br-startup-card">
    <div class="br-startup-icon">🔐</div>
    <div class="br-startup-title">浏览器阅读器已加密</div>
    <div class="br-startup-hint">请输入在设置中心设置的开屏密码，验证通过后才能进入并使用阅读器</div>
    <div class="br-pwd-row">
      <input type="password" class="br-startup-pwd" id="brStartupPwd" placeholder="请输入开屏密码" autocomplete="off" />
      <button type="button" class="br-startup-eye" id="brStartupEye" title="显示/隐藏密码" aria-label="显示或隐藏密码">
        <svg class="br-startup-eye-open" viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M1 12s4-7 11-7 11 7 11 7-4 7-11 7-11-7-11-7z"/><circle cx="12" cy="12" r="3"/></svg>
        <svg class="br-startup-eye-off" viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/></svg>
      </button>
    </div>
    <button class="br-startup-btn" id="brStartupBtn">进入阅读器</button>
    <div class="br-startup-msg" id="brStartupMsg"></div>
  </div>
</div>
"""

STARTUP_GATE_JS = r"""
/* === 浏览器阅读器开屏密码校验 === */
(function(){
  'use strict';
  if (window.__BR_STARTUP_PASSWORD_ENABLED__ !== true) return;

  var K = [
    0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
    0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
    0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
    0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
    0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
    0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
    0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
    0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2
  ];
  var H0 = [0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19];

  function brSha256Hex(str){
    var bytes;
    if (typeof TextEncoder !== 'undefined') { bytes = new TextEncoder().encode(str); }
    else {
      var bin = unescape(encodeURIComponent(str));
      bytes = [];
      for (var q=0;q<bin.length;q++) bytes.push(bin.charCodeAt(q));
    }
    var bitLen = bytes.length * 8;
    var total = ((bytes.length + 9 + 63) >> 6) << 6;
    var msg = new Uint8Array(total);
    msg.set(bytes);
    msg[bytes.length] = 0x80;
    var hi = Math.floor(bitLen / 4294967296), lo = bitLen >>> 0;
    msg[total-8]=(hi>>>24)&255; msg[total-7]=(hi>>>16)&255;
    msg[total-6]=(hi>>>8)&255;  msg[total-5]=hi&255;
    msg[total-4]=(lo>>>24)&255; msg[total-3]=(lo>>>16)&255;
    msg[total-2]=(lo>>>8)&255;  msg[total-1]=lo&255;
    var H = H0.slice(), w = new Int32Array(64);
    function rotr(x,n){ return (x>>>n)|(x<<(32-n)); }
    for (var off=0; off<total; off+=64){
      for (var t=0;t<16;t++){
        w[t]=(msg[off+t*4]<<24)|(msg[off+t*4+1]<<16)|(msg[off+t*4+2]<<8)|msg[off+t*4+3];
      }
      for (t=16;t<64;t++){
        var x=w[t-15], y=w[t-2];
        var s0=rotr(x,7)^rotr(x,18)^(x>>>3);
        var s1=rotr(y,17)^rotr(y,19)^(y>>>10);
        w[t]=(w[t-16]+s0+w[t-7]+s1)|0;
      }
      var a=H[0],b=H[1],c=H[2],d=H[3],e=H[4],f=H[5],g=H[6],h=H[7];
      for (t=0;t<64;t++){
        var S1=rotr(e,6)^rotr(e,11)^rotr(e,25);
        var ch=(e&f)^((~e)&g);
        var t1=(h+S1+ch+K[t]+w[t])|0;
        var S0=rotr(a,2)^rotr(a,13)^rotr(a,22);
        var maj=(a&b)^(a&c)^(b&c);
        var t2=(S0+maj)|0;
        h=g; g=f; f=e; e=(d+t1)|0; d=c; c=b; b=a; a=(t1+t2)|0;
      }
      H[0]=(H[0]+a)|0; H[1]=(H[1]+b)|0; H[2]=(H[2]+c)|0; H[3]=(H[3]+d)|0;
      H[4]=(H[4]+e)|0; H[5]=(H[5]+f)|0; H[6]=(H[6]+g)|0; H[7]=(H[7]+h)|0;
    }
    var hex='';
    for (var i=0;i<8;i++) hex += ('00000000'+(H[i]>>>0).toString(16)).slice(-8);
    return hex;
  }

  function brMsg(m){ var e=document.getElementById('brStartupMsg'); if(e) e.textContent=m||''; }
  function brToggleEye(){
    var btn=document.getElementById('brStartupEye'), inp=document.getElementById('brStartupPwd');
    if(!btn||!inp) return;
    var on=btn.classList.toggle('br-startup-eye-on');
    inp.type=on?'text':'password';
    if(on) inp.focus();
  }
  function brUnlock(){
    var inp=document.getElementById('brStartupPwd'), val=inp?inp.value:'';
    var expected=window.__BR_STARTUP_PASSWORD_HASH__||'';
    if(!val){ brMsg('请输入开屏密码'); return; }
    if(!expected){ brMsg('尚未在设置中心设置开屏密码，无法进入'); return; }
    if(brSha256Hex(val)!==expected){
      brMsg('开屏密码错误，请重试');
      if(inp){ inp.value=''; inp.focus(); }
      return;
    }
    brMsg('');
    /* file:// 页面里 document.cookie 不可用（或每个文件相互隔离），只写 cookie 会导致
       每打开一本书都要重新输密码。localStorage 在同一浏览器下跨 file:// 页面共享，
       作为主存储；摘要与当前密码哈希绑定，改密码后自动失效。 */
    try { localStorage.setItem('br_startup_unlocked_hash', expected); } catch(e){}
    try { document.cookie = 'br_startup_unlocked_hash=' + encodeURIComponent(expected) + '; Path=/; SameSite=Lax'; } catch(e){}
    try { sessionStorage.removeItem('br_startup_unlocked_hash'); } catch(e) {}
    if (inp) { inp.value = ''; try { inp.blur(); } catch(e) {} }
    document.documentElement.classList.remove('br-startup-locked');
    try { window.dispatchEvent(new Event('br-startup-unlocked')); } catch(e) {}
  }
  function brInit(){
    var btn=document.getElementById('brStartupBtn'); if(btn) btn.addEventListener('click', brUnlock);
    var inp=document.getElementById('brStartupPwd');
    if(inp){
      inp.addEventListener('keydown', function(e){ if(e.key==='Enter'){ e.preventDefault(); brUnlock(); } });
      inp.addEventListener('input', function(){ brMsg(''); });
      setTimeout(function(){ try{ inp.focus(); }catch(e){} }, 50);
    }
    var eye=document.getElementById('brStartupEye'); if(eye) eye.addEventListener('click', brToggleEye);
  }
  if(document.readyState==='loading'){ document.addEventListener('DOMContentLoaded', brInit); }
  else { brInit(); }
})();
"""


# --------------------------------------------------------------------------- #
# 6. 局域网书库入口页（在线 / 离线共用同一页面）
# --------------------------------------------------------------------------- #
# 书库专属视觉层：只作用于入口页，不注入 file:// 阅读器页面。
# 放在 __RESPONSIVE_CSS__ 之后，可覆盖共享样式里的书库布局默认值。
PORTAL_CSS = r"""
:root{
  --br-accent:#4f7cff; --br-accent-soft:rgba(79,124,255,.10);
  --br-hero-a:#eef3ff; --br-hero-b:#f7f0ff;
  --br-chip-bg:#f1f4fa; --br-chip-fg:#5f6879; --br-tab-bg:#e9edf5;
  --br-nav-bg:rgba(255,255,255,.88);
  --br-dup-selected:#e5484d; --br-dup-selected-bg:rgba(229,72,77,.12);
}
html.br-dark{
  --br-page-bg:#0f1116; --br-page-fg:#e8ebf2; --br-card-bg:#191d26;
  --br-nav-border:#2a2f3a; --br-nav-fg:#dfe4ee;
  --br-accent:#7d9bff; --br-accent-soft:rgba(125,155,255,.13);
  --br-hero-a:#1a2440; --br-hero-b:#1b1a2c;
  --br-chip-bg:#222733; --br-chip-fg:#aab3c5; --br-tab-bg:#1d222c;
  --br-nav-bg:rgba(20,23,31,.88);
  --br-dup-selected:#ff7b72; --br-dup-selected-bg:rgba(255,123,114,.18);
}

/* ---- 顶部 Hero ---- */
.br-portal-hero{
  position:relative; overflow:hidden; border-radius:22px; padding:22px 24px 18px;
  background:linear-gradient(120deg,var(--br-hero-a),var(--br-hero-b) 58%,var(--br-card-bg));
  border:1px solid var(--br-nav-border); box-shadow:0 10px 30px rgba(31,55,110,.06);
}
.br-portal-hero::before{
  content:''; position:absolute; right:-70px; top:-120px; width:260px; height:260px;
  border-radius:50%; background:radial-gradient(circle,rgba(84,124,255,.22),transparent 70%); pointer-events:none;
}
.br-portal-hero::after{
  content:''; position:absolute; left:36%; bottom:-150px; width:230px; height:230px;
  border-radius:50%; background:radial-gradient(circle,rgba(168,110,255,.14),transparent 70%); pointer-events:none;
}
.br-portal-hero > * { position:relative; z-index:1; }
.br-portal-hero-main{ display:flex; align-items:center; justify-content:space-between; gap:14px; flex-wrap:wrap; }
.br-portal-brand{ display:flex; align-items:center; gap:13px; min-width:0; }
.br-portal-logo{
  flex:0 0 46px; width:46px; height:46px; border-radius:14px; display:flex; align-items:center;
  justify-content:center; color:#fff; font-size:23px; font-weight:700; letter-spacing:-1px;
  background:linear-gradient(140deg,#4f7cff,#8b5cf6); box-shadow:0 6px 16px rgba(79,124,255,.32);
}
.br-portal-brand-text{ min-width:0; }
.br-portal-brand h1{ margin:0; font-size:23px; font-weight:700; letter-spacing:.5px; line-height:1.25; }
.br-portal-brand p{ margin:3px 0 0; font-size:12px; opacity:.58; }
.br-portal-hero-actions{ display:flex; align-items:center; gap:8px; margin-left:auto; }
.br-portal-hero .br-net-badge{
  display:inline-flex; align-items:center; gap:7px; font-size:12px; font-weight:600;
  padding:7px 11px; border-radius:999px; background:var(--br-card-bg);
  border:1px solid var(--br-nav-border); box-shadow:0 2px 8px rgba(31,55,110,.05);
}
.br-portal-hero .br-net-badge::before{ content:''; width:7px; height:7px; border-radius:50%; background:currentColor; }
.br-portal-hero .br-net-badge.online{ background:rgba(46,160,67,.12); color:#2ea043; }
.br-portal-hero .br-net-badge.offline{ background:rgba(220,80,60,.12); color:#d4503c; }
.br-portal-icon-btn{
  display:inline-flex; align-items:center; justify-content:center; gap:7px; height:38px; min-width:38px;
  padding:0 10px; border-radius:11px; border:1px solid var(--br-nav-border);
  background:var(--br-card-bg); color:inherit; cursor:pointer; font-size:13px;
  transition:transform .16s ease, box-shadow .16s ease, border-color .16s ease;
}
.br-portal-icon-btn svg{ width:17px; height:17px; flex:0 0 17px; }
.br-portal-icon-btn span{ display:none; }
.br-portal-icon-btn:hover{ transform:translateY(-1px); border-color:var(--br-accent); box-shadow:0 5px 14px rgba(79,124,255,.16); }
.br-portal-icon-btn:active{ transform:scale(.96); }
.br-portal-hero-foot{ display:flex; align-items:center; gap:10px; margin-top:18px; font-size:12.5px; opacity:.8; flex-wrap:wrap; }
.br-portal-count{
  font-weight:650; font-size:12px; padding:5px 10px; border-radius:999px;
  background:var(--br-accent-soft); color:var(--br-accent); display:inline-flex; align-items:center;
}
.br-portal-divider{ width:1px; height:13px; background:var(--br-nav-border); opacity:.8; }

/* ---- 搜索 + 在线/离线分段控件 ---- */
.br-portal-controls{ display:flex; align-items:center; gap:12px; margin-top:18px; flex-wrap:wrap; }
/* 整理与分组工具条：排序 / 分组 / 智能书单，窄屏自动换行 */
.br-organize-bar{ display:flex; align-items:center; gap:6px; flex-wrap:wrap; }
.br-organize-bar select, .br-organize-bar button{
  min-height:34px; padding:0 8px; border-radius:8px; border:1px solid var(--br-nav-border,#ddd);
  background:var(--br-card-bg,#fff); color:inherit; font-size:12px; cursor:pointer;
}
.br-group-head{ grid-column:1/-1; margin:12px 2px 2px; font-size:14px; font-weight:600; opacity:.75; }
/* 继续阅读：横向快捷条，卡片沿用书库统一样式 */
.br-recent-section{ margin-top:18px; }
.br-recent-head{ display:flex; align-items:center; justify-content:space-between; gap:12px; }
.br-recent-head h2{ margin:0; font-size:16px; }
.br-recent-head button{
  min-height:32px; padding:0 10px; border-radius:8px; border:1px solid var(--br-nav-border,#ddd);
  background:var(--br-card-bg,#fff); color:inherit; font-size:12px; cursor:pointer;
}
.br-recent-strip{
  display:flex; gap:12px; overflow-x:auto; padding:10px 2px 14px; scroll-snap-type:x mandatory;
}
.br-recent-strip .book-card{ flex:0 0 220px; scroll-snap-align:start; margin:0; }
.br-search-wrap{ position:relative; flex:1 1 260px; min-width:0; }
.br-search-icon{
  position:absolute; left:15px; top:50%; transform:translateY(-50%); width:17px; height:17px;
  color:var(--br-page-fg); opacity:.42; pointer-events:none;
}
.br-portal input[type=search]{
  height:46px; padding:0 14px 0 42px; border-radius:14px; font-size:14px;
  border:1px solid var(--br-nav-border); background:var(--br-card-bg); color:inherit;
  box-shadow:0 1px 2px rgba(16,24,40,.03); outline:none; transition:border-color .16s, box-shadow .16s;
}
.br-portal input[type=search]::placeholder{ opacity:.48; }
.br-portal input[type=search]:focus{ border-color:var(--br-accent); box-shadow:0 0 0 3px var(--br-accent-soft); }
.br-portal-tabs{
  display:inline-flex; align-items:center; gap:3px; padding:4px; border-radius:14px;
  background:var(--br-tab-bg); flex:0 0 auto;
}
.br-portal-tab{
  height:38px; padding:0 17px; border:0; border-radius:11px; background:transparent; color:inherit;
  font-size:13.5px; opacity:.62; cursor:pointer; white-space:nowrap; transition:all .16s ease;
}
.br-portal-tab:hover{ opacity:.9; }
.br-portal-tab.active{
  opacity:1; font-weight:650; color:var(--br-accent); background:var(--br-card-bg);
  box-shadow:0 2px 8px rgba(31,55,110,.10);
}
/* ---- 书库筛选弹窗 ---- */
.br-filter-modal{
  position:fixed; inset:0; z-index:10000; display:none; align-items:center; justify-content:center;
  padding:16px; background:rgba(16,24,40,.42); backdrop-filter:blur(3px);
}
.br-filter-modal.open{ display:flex; }
.br-filter-panel{
  width:min(540px,94vw); max-height:88vh; overflow:auto; padding:18px 20px;
  border-radius:18px; border:1px solid var(--br-nav-border); background:var(--br-card-bg); color:var(--br-page-fg);
  box-shadow:0 18px 50px rgba(16,24,40,.22);
}
.br-filter-head{ display:flex; align-items:center; justify-content:space-between; }
.br-filter-head h3{ margin:0; font-size:17px; font-weight:700; }
.br-filter-close{
  width:44px; height:44px; border:0; border-radius:11px; background:transparent; color:inherit;
  font-size:20px; line-height:1; cursor:pointer; opacity:.55;
}
.br-filter-close:hover{ opacity:1; background:var(--br-accent-soft); }
.br-filter-desc{ margin:8px 0 0; font-size:12px; opacity:.58; }
.br-filter-section{ display:block; margin:14px 0 5px; font-size:13px; font-weight:650; color:var(--br-accent); }
.br-filter-modal select[multiple]{
  width:100%; min-height:118px; padding:6px; border-radius:12px; border:1px solid var(--br-nav-border);
  background:var(--br-card-bg); color:inherit; font-size:13px; outline:none;
}
.br-filter-modal select[multiple]:focus{ border-color:var(--br-accent); box-shadow:0 0 0 3px var(--br-accent-soft); }
.br-filter-modal select[multiple] option{ padding:5px 7px; border-radius:7px; }
.br-filter-options{ display:flex; flex-wrap:wrap; gap:12px; }
.br-filter-options label{ display:inline-flex; align-items:center; gap:5px; font-size:13px; cursor:pointer; }
/* 书库统计与健康 */
.br-stats-row{ display:flex; justify-content:space-between; gap:12px; padding:9px 2px; border-bottom:1px solid var(--br-nav-border); font-size:14px; }
.br-stats-row strong{ font-variant-numeric:tabular-nums; }
.br-stats-note{ margin:12px 0 0; font-size:12px; line-height:1.6; opacity:.72; word-break:break-all; }
.br-stats-row.br-stats-clickable{ cursor:pointer; border-radius:8px; padding:9px 8px; }
.br-stats-row.br-stats-clickable:hover{ background:var(--br-accent-soft); }
/* ---- 疑似重复人工排查（大弹窗：分组 + 成员 + 正文预览） ---- */
.br-dup-panel{
  width:min(1080px,96vw); height:min(88vh,860px); max-height:88vh;
  display:flex; flex-direction:column; padding:16px 18px; overflow:hidden;
  border-radius:18px; border:1px solid var(--br-nav-border);
  background:var(--br-card-bg); color:var(--br-page-fg);
  box-shadow:0 18px 50px rgba(16,24,40,.28);
}
.br-dup-toolbar{
  display:flex; align-items:center; flex-wrap:wrap; gap:12px;
  margin-top:10px; padding:8px 0; border-top:1px solid var(--br-nav-border);
  border-bottom:1px solid var(--br-nav-border); font-size:13px;
}
.br-dup-toolbar label{ display:inline-flex; align-items:center; gap:5px; cursor:pointer; }
.br-dup-toolbar .br-dup-spacer{ flex:1; }
.br-dup-danger{
  padding:6px 14px; border-radius:9px; border:1px solid #d9534f; background:#d9534f;
  color:#fff; cursor:pointer; font-size:13px;
}
.br-dup-danger:disabled{ opacity:.45; cursor:not-allowed; }
.br-dup-layout{ display:flex; gap:12px; flex:1; min-height:0; margin-top:10px; }
.br-dup-groups{
  width:270px; flex:0 0 270px; overflow-y:auto; padding-right:8px;
  border-right:1px solid var(--br-nav-border);
}
.br-dup-group{
  display:block; width:100%; text-align:left; margin-bottom:6px; padding:9px 10px;
  border-radius:10px; border:1px solid transparent; background:transparent; color:inherit;
  cursor:pointer; font-size:13px; line-height:1.4;
}
.br-dup-group:hover{ background:var(--br-accent-soft); }
.br-dup-group.active{ background:var(--br-accent-soft); border-color:var(--br-accent); }
.br-dup-group-index{
  display:inline-block; min-width:26px; margin-right:4px;
  color:var(--br-accent); font-weight:750; font-size:12px; font-variant-numeric:tabular-nums;
}
.br-dup-group small{ display:block; margin-top:3px; opacity:.62; font-size:11px; }
.br-dup-selected-count{
  display:inline-block; margin-top:5px; padding:2px 7px; border-radius:999px;
  background:var(--br-dup-selected-bg); color:var(--br-dup-selected);
  font-size:11px; font-weight:700; line-height:1.4;
}
.br-dup-selected-count strong{
  margin-left:3px; font-size:12px; font-weight:800; font-variant-numeric:tabular-nums;
}
.br-dup-toolbar .br-dup-selected-count{ margin-top:0; margin-left:2px; vertical-align:middle; }
.br-dup-members{ flex:1; min-width:0; overflow-y:auto; padding-right:4px; }
.br-dup-member{
  display:flex; align-items:center; gap:10px; padding:10px 8px;
  border-bottom:1px solid var(--br-nav-border); font-size:13px;
}
.br-dup-member:hover{ background:var(--br-accent-soft); }
.br-dup-member input[type=checkbox]{ width:18px; height:18px; flex:0 0 auto; accent-color:var(--br-accent); cursor:pointer; }
.br-dup-member-main{ flex:1; min-width:0; cursor:pointer; }
.br-dup-member-main strong{ display:block; font-weight:600; word-break:break-all; }
.br-dup-member-meta{ display:flex; flex-wrap:wrap; gap:10px; margin-top:4px; font-size:12px; opacity:.66; }
.br-dup-excerpt{
  margin-top:6px; font-size:12px; line-height:1.6; opacity:.72;
  display:-webkit-box; -webkit-line-clamp:4; -webkit-box-orient:vertical; overflow:hidden;
  word-break:break-all;
}
.br-dup-preview-btn{
  flex:0 0 auto; padding:5px 10px; border-radius:8px; border:1px solid var(--br-nav-border);
  background:transparent; color:inherit; cursor:pointer; font-size:12px;
}
.br-dup-preview-btn:hover{ border-color:var(--br-accent); color:var(--br-accent); }
.br-dup-member-actions{ display:flex; flex-direction:column; gap:6px; flex:0 0 auto; align-items:stretch; }
.br-dup-editor-btn{
  flex:0 0 auto; padding:5px 10px; border-radius:8px; border:1px solid var(--br-nav-border);
  background:transparent; color:inherit; cursor:pointer; font-size:12px; white-space:nowrap;
}
.br-dup-editor-btn:hover{ border-color:var(--br-accent); color:var(--br-accent); }
.br-dup-editor-menu{
  position:fixed; z-index:10020; min-width:148px; padding:6px;
  border-radius:10px; border:1px solid var(--br-nav-border);
  background:var(--br-card-bg); color:var(--br-page-fg);
  box-shadow:0 12px 34px rgba(15,23,42,.22);
}
.br-dup-editor-menu[hidden]{ display:none; }
.br-dup-editor-menu button{
  display:block; width:100%; text-align:left; padding:8px 10px; border:0; border-radius:6px;
  background:transparent; color:inherit; cursor:pointer; font-size:13px; white-space:nowrap;
}
.br-dup-editor-menu button:hover{ background:var(--br-accent-soft); color:var(--br-accent); }
.br-dup-empty{ padding:32px 12px; text-align:center; opacity:.65; font-size:13px; }
.br-dup-preview-panel{
  width:min(760px,94vw); max-height:86vh; overflow:auto; padding:18px 20px;
  border-radius:18px; border:1px solid var(--br-nav-border);
  background:var(--br-card-bg); color:var(--br-page-fg);
  box-shadow:0 18px 50px rgba(16,24,40,.28);
}
.br-dup-preview-meta{
  display:flex; flex-wrap:wrap; gap:12px; margin:10px 0;
  font-size:12px; opacity:.7;
}
.br-dup-preview-text{
  white-space:pre-wrap; word-break:break-word; font-size:14px; line-height:1.8;
  padding:12px 14px; border-radius:12px; border:1px solid var(--br-nav-border);
  max-height:52vh; overflow:auto;
}
.br-dup-preview-actions{ display:flex; justify-content:flex-end; gap:8px; margin-top:12px; }
@media (max-width:720px){
  .br-dup-layout{ flex-direction:column; }
  .br-dup-groups{ width:auto; flex:0 0 auto; max-height:150px; border-right:0; border-bottom:1px solid var(--br-nav-border); padding:0 0 8px; }
  .br-dup-member-actions{ flex-direction:row; flex-wrap:wrap; justify-content:flex-end; max-width:110px; }
}
.br-filter-options input[type=radio]{ accent-color:var(--br-accent); }
.br-filter-inputs{ display:flex; gap:10px; margin-top:5px; }
.br-filter-inputs input{
  flex:1; min-width:0; height:38px; padding:0 10px; border-radius:10px; border:1px solid var(--br-nav-border);
  background:var(--br-card-bg); color:inherit; outline:none; font-size:13px;
}
.br-filter-inputs input:focus{ border-color:var(--br-accent); box-shadow:0 0 0 3px var(--br-accent-soft); }
.br-filter-actions{ display:flex; justify-content:flex-end; gap:8px; margin-top:18px; }
.br-filter-actions button{
  height:38px; padding:0 14px; border-radius:10px; border:1px solid var(--br-nav-border);
  background:transparent; color:inherit; cursor:pointer; font-size:13px;
}
.br-filter-actions button:hover{ border-color:var(--br-accent); }
.br-filter-actions .br-filter-primary{ background:var(--br-accent); border-color:var(--br-accent); color:#fff; font-weight:650; }
.br-filter-actions .br-filter-primary:hover{ filter:brightness(1.05); }
/* ---- 本地书籍管理（清理）---- */
.br-manage-local-btn{ display:none; }
.br-portal-tabs.manage-visible .br-manage-local-btn{ display:inline-flex; align-items:center; }
.br-local-manage-bar{
  display:flex; flex-wrap:wrap; align-items:center; gap:8px; margin-top:10px; padding:10px 12px;
  border-radius:12px; background:var(--br-card-bg); border:1px solid var(--br-nav-border);
}
.br-local-select-all{ display:inline-flex; align-items:center; gap:6px; font-size:13px; cursor:pointer; }
.br-local-manage-bar button{
  padding:6px 12px; border-radius:9px; border:1px solid var(--br-nav-border);
  background:transparent; color:inherit; cursor:pointer; font-size:13px;
}
.br-local-manage-bar button.br-local-danger{ color:#c0392b; border-color:#e6b0aa; }
html.br-dark .br-local-manage-bar button.br-local-danger{ color:#ff8a80; border-color:#7f3a33; }
.br-portal .book-card.select-mode{ cursor:default; }
.br-card-check{ display:none; align-items:center; justify-content:center; flex:0 0 auto; width:20px; height:20px; }
.br-portal.manage-mode .br-card-check{ display:flex; }
.br-portal.manage-mode .book-card{ cursor:pointer; }
.br-portal.manage-mode .book-card.selected{ outline:2px solid var(--br-accent); outline-offset:-2px; }
}

/* ---- 书籍卡片 ---- */
.br-portal .book-grid{ gap:14px; margin-top:18px; grid-template-columns:repeat(auto-fill,minmax(280px,1fr)); }
.br-portal .book-card{
  position:relative; display:flex; align-items:center; gap:14px; min-height:106px; padding:14px;
  border-radius:16px; background:var(--br-card-bg); border:1px solid var(--br-nav-border);
  box-shadow:0 1px 2px rgba(16,24,40,.03),0 8px 24px rgba(16,24,40,.045);
  overflow:hidden; transition:transform .18s ease, box-shadow .18s ease, border-color .18s ease;
}
.br-portal .book-card::before{
  content:''; position:absolute; left:0; top:16px; bottom:16px; width:3px;
  border-radius:0 3px 3px 0; background:var(--br-accent); opacity:0; transition:opacity .18s ease;
}
@media (hover:hover){
  .br-portal .book-card:hover{ transform:translateY(-3px); border-color:rgba(79,124,255,.38); box-shadow:0 14px 30px rgba(31,55,110,.13); }
  .br-portal .book-card:hover::before{ opacity:1; }
  .br-portal .book-card:hover .book-arrow{ opacity:.9; transform:translateX(3px); }
}
.br-portal .book-card:active{ transform:scale(.992); }
.book-cover{
  flex:0 0 54px; width:54px; height:74px; border-radius:7px 10px 10px 7px;
  display:flex; align-items:center; justify-content:center; color:#fff; font-size:26px; font-weight:600;
  font-family:"Songti SC","STSong",Georgia,serif; text-shadow:0 1px 2px rgba(0,0,0,.18);
  background:linear-gradient(145deg,var(--cover-a),var(--cover-b));
  box-shadow:inset 4px 0 0 rgba(255,255,255,.18),inset -7px 0 12px rgba(0,0,0,.10),0 5px 12px rgba(20,30,60,.16);
  user-select:none;
}
.book-cover--0{--cover-a:#6a8dff;--cover-b:#8f6aff}
.book-cover--1{--cover-a:#ff9a76;--cover-b:#f2688f}
.book-cover--2{--cover-a:#37c2a6;--cover-b:#2e8fd6}
.book-cover--3{--cover-a:#f7b955;--cover-b:#ec7b4b}
.book-cover--4{--cover-a:#8e7bff;--cover-b:#5a6fe0}
.book-cover--5{--cover-a:#5bc0eb;--cover-b:#4b7ce8}
.book-meta{ flex:1 1 auto; min-width:0; }
.br-portal .book-card h3{
  margin:0 0 5px; font-size:15.5px; font-weight:650; line-height:1.4;
  display:-webkit-box; -webkit-box-orient:vertical; -webkit-line-clamp:2;
  overflow:hidden; word-break:break-all;
}
.br-portal .book-card .book-author{
  margin:0; font-size:12.5px; opacity:.6; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
}
.br-portal .book-card .book-categories{
  margin:3px 0 0; font-size:12px; opacity:.75; color:var(--br-accent, #4c8bf5);
  white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
}
/* P6.16：跨设备继续阅读提示，与分类行同层级但不抢主标题 */
.br-portal .book-card .book-last-read{
  margin:4px 0 0; font-size:12px; line-height:1.35; color:var(--br-accent, #4c8bf5);
  white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
}
.book-chips{ display:flex; flex-wrap:wrap; gap:6px; margin-top:9px; }
.book-chip{
  font-size:11px; line-height:1; padding:5px 8px; border-radius:6px; white-space:nowrap;
  background:var(--br-chip-bg); color:var(--br-chip-fg); border:1px solid var(--br-nav-border);
}
.book-chip--offline{ background:var(--br-accent-soft); color:var(--br-accent); border-color:transparent; }
.book-arrow{
  flex:0 0 auto; font-size:25px; line-height:1; color:var(--br-accent); opacity:.32;
  margin-left:2px; transition:transform .18s ease, opacity .18s ease; user-select:none;
}
.book-download{
  flex:0 0 auto; min-height:22px; padding:3px 8px; margin-left:0;
  border-radius:6px; border:1px solid var(--br-nav-border); background:var(--br-card-bg);
  color:var(--br-accent); font-size:11px; font-weight:650; white-space:nowrap; cursor:pointer;
}
.book-download:hover{ border-color:var(--br-accent); background:var(--br-accent-soft); }
.book-download:disabled{ opacity:.5; cursor:default; }

/* ---- 空状态 ---- */
.br-portal-empty{
  display:none; flex-direction:column; align-items:center; justify-content:center; gap:14px;
  padding:60px 16px; text-align:center; color:var(--br-page-fg); opacity:1;
}
.br-portal-empty-icon{
  width:54px; height:70px; border-radius:7px 11px 11px 7px; display:flex; align-items:center;
  justify-content:center; font-size:25px; color:#fff; font-family:"Songti SC","STSong",Georgia,serif;
  background:linear-gradient(145deg,#b9c8ee,#8fa4d6); box-shadow:0 10px 24px rgba(40,60,110,.18);
}
.br-portal-empty-text{ font-size:14px; opacity:.6; }

/* ---- 分页（列表顶部与底部各一个，共享同一状态） ---- */
.br-portal-pager{ display:none; align-items:center; justify-content:center; flex-wrap:wrap; gap:6px; margin:22px 0 6px; }
.br-portal-pager-top{ margin:14px 0 0; }
.br-pager-numbers{ display:flex; align-items:center; gap:6px; }
.br-pager-btn,.br-pager-num{
  min-width:36px; height:36px; padding:0 10px; border-radius:10px; border:1px solid var(--br-nav-border);
  background:var(--br-card-bg); color:inherit; font-size:14px; cursor:pointer;
  display:inline-flex; align-items:center; justify-content:center; transition:all .16s ease;
}
.br-pager-btn{ font-size:19px; line-height:1; }
.br-pager-btn:hover:not(:disabled),.br-pager-num:hover:not(.active){
  border-color:var(--br-accent); color:var(--br-accent); transform:translateY(-1px);
}
.br-pager-btn:disabled{ opacity:.35; cursor:default; }
.br-pager-num.active{
  background:var(--br-accent); border-color:var(--br-accent); color:#fff; font-weight:650;
  box-shadow:0 4px 12px rgba(79,124,255,.24);
}
.br-pager-ellipsis{ padding:0 4px; opacity:.5; font-size:13px; }
.br-pager-info{ font-size:12.5px; opacity:.6; margin-left:8px; white-space:nowrap; }
.br-pager-jump{ display:inline-flex; align-items:center; gap:5px; margin-left:8px; font-size:12.5px; opacity:.8; white-space:nowrap; }
.br-pager-jump-input{
  width:56px; height:36px; padding:0 6px; text-align:center; border-radius:10px;
  border:1px solid var(--br-nav-border); background:var(--br-card-bg); color:inherit; font-size:13px;
}
.br-pager-jump-btn{
  height:36px; padding:0 10px; border-radius:10px; border:1px solid var(--br-nav-border);
  background:var(--br-card-bg); color:inherit; font-size:12.5px; cursor:pointer;
  display:inline-flex; align-items:center; justify-content:center;
}
.br-pager-jump-btn:hover{ border-color:var(--br-accent); color:var(--br-accent); }
.br-author-filter{
  display:none; align-items:center; gap:10px; flex-wrap:wrap; margin:10px 0 0;
  padding:7px 10px; border-radius:8px; background:#eef5ff;
  border:1px solid #cfe0ff; font-size:13px; color:#24324a;
}
.br-author-filter button{
  border:1px solid #cfd6e2; background:#fff; color:#24324a;
  padding:4px 10px; border-radius:6px; cursor:pointer; font-size:12px;
}
.br-author-filter button:hover{ border-color:#2f7cf6; color:#2f7cf6; }
.book-author.br-author-link, .br-file-cell.author.br-author-link{ cursor:pointer; }
.book-author.br-author-link:hover, .br-file-cell.author.br-author-link:hover{
  color:var(--br-accent); opacity:1; text-decoration:underline;
}

/* ---- 底部导航（仅书库页） ---- */
.br-portal-nav{
  background:var(--br-nav-bg); backdrop-filter:saturate(180%) blur(16px);
  -webkit-backdrop-filter:saturate(180%) blur(16px);
  border-top:1px solid var(--br-nav-border); box-shadow:0 -6px 24px rgba(16,24,40,.06);
}
.br-portal-nav button.active::before{
  content:''; position:absolute; top:0; left:50%; transform:translateX(-50%);
  width:26px; height:3px; border-radius:0 0 3px 3px; background:var(--br-accent);
}
.br-portal-nav button.active{ position:relative; }
html.br-dark .br-portal-nav{ --br-nav-bg:rgba(20,23,31,.88); --br-nav-fg:#dfe4ee; }
html.br-dark .br-portal-icon-btn{ background:rgba(255,255,255,.06); }
html.br-dark .br-portal .book-card{ box-shadow:0 8px 24px rgba(0,0,0,.22); }

/* ---- 全屏设置页 / 离线阅读页与书库同一套配色 ---- */
.br-settings-view.open{ background:var(--br-page-bg); color:var(--br-page-fg); }
.br-portal-offline-reader.open{ background:var(--br-page-bg); color:var(--br-page-fg); }

@media (min-width:769px){
  .br-portal-icon-btn span{ display:inline; }
  /* P9.2：新增图标只服务窄屏，宽屏保留原纯文字按钮，避免文字折行 */
  #exportNotesBtn svg, #exportNotesMdBtn svg, #importNotesBtn svg,
  #backupExportBtn svg, #backupImportBtn svg, #undoDeleteBtn svg, #libraryStatsBtn svg { display:none; }
  .br-portal-hero{ padding:26px 28px 20px; }
  .br-portal-brand h1{ font-size:26px; }
  /* 宽屏独立设置页沿用书库的圆角卡片与按钮语言 */
  .br-settings-view.open .br-setting-row input[type=range]{ flex:1 1 220px; }
  .br-settings-view.open .br-setting-row .br-value{ min-width:44px; text-align:right; font-size:13px; opacity:.65; }
  .br-settings-view.open .br-setting-actions button{
    min-height:42px; padding:0 18px; font-size:14px; cursor:pointer;
    transition:transform .16s ease, box-shadow .16s ease;
  }
  .br-settings-view.open .br-setting-actions button:hover{ transform:translateY(-1px); box-shadow:0 6px 16px rgba(31,55,110,.12); }
  .br-settings-view.open .br-setting-actions button.primary{
    background:var(--br-accent); border-color:var(--br-accent); color:#fff; font-weight:650;
  }
}
@media (max-width:768px){
  .br-portal .book-grid{ grid-template-columns:1fr; gap:10px; margin-top:14px; }
  .br-portal-hero{ border-radius:18px; padding:18px 16px 15px; }
  /* 手机端品牌占一行、工具按钮独占一行并可折行：9 个图标 + 徽章在 390px 下
     单行放不下，原先 nowrap + flex:0 0 auto 会把末尾撤销/统计/筛选/设置裁掉。 */
  .br-portal-hero-main{ flex-wrap:wrap; gap:12px; }
  .br-portal-brand{ flex:1 1 100%; }
  .br-portal-brand-text{ overflow:hidden; }
  .br-portal-logo{ flex-basis:42px; width:42px; height:42px; font-size:21px; border-radius:12px; }
  .br-portal-brand h1{ font-size:20px; }
  .br-portal-brand p{ font-size:11.5px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .br-portal-hero-actions{ flex:1 1 100%; gap:6px; flex-wrap:wrap; margin-left:0; }
  .br-portal-hero-actions .br-net-badge{ margin-right:auto; }
  .br-portal-hero .br-net-badge{ padding:6px 9px; font-size:11px; }
  .br-portal-icon-btn{ position:relative; height:34px; min-width:34px; padding:0 7px; }
  /* 视觉保持紧凑，命中区扩到 44×44，避免窄屏误触 */
  .br-portal-icon-btn::after{ content:''; position:absolute; left:50%; top:50%; width:44px; height:44px; transform:translate(-50%,-50%); }
  .br-organize-bar select, .br-organize-bar button{ min-height:44px; }
  /* 手机端设置走底部导航的独立页面，Hero 里只保留刷新，避免按钮过挤 */
  .br-portal-hero .br-portal-settings-btn{ display:none; }
  .br-portal-hero-foot{ margin-top:14px; }
  .br-portal-controls{ margin-top:14px; gap:10px; }
  .br-organize-bar{ width:100%; }
  .br-organize-bar select, .br-organize-bar button{ flex:1 1 auto; min-width:72px; }
  .br-search-wrap{ flex-basis:100%; }
  .br-portal-tabs{ width:100%; }
  .br-portal-tab{ flex:1; padding:0 8px; }
  .br-portal .book-card{ min-height:96px; padding:12px; gap:12px; border-radius:14px; }
  .book-cover{ flex-basis:48px; width:48px; height:66px; font-size:23px; }
  .br-portal .book-card h3{ font-size:15px; }
  .br-portal-pager{ gap:5px; margin:18px 0 4px; }
  .br-portal-pager-top{ margin:10px 0 0; }
  .br-pager-btn,.br-pager-num{ min-width:44px; height:44px; border-radius:11px; padding:0 8px; }
  .br-pager-info{ width:100%; text-align:center; margin:8px 0 0; }
  .br-pager-jump{ margin:6px 0 0; }
  .br-pager-jump-input{ width:52px; height:44px; border-radius:11px; }
  .br-pager-jump-btn{ height:44px; border-radius:11px; padding:0 10px; }
}
@media (prefers-reduced-motion:reduce){
  .br-portal .book-card,.br-portal-icon-btn,.br-portal-tab,.book-arrow,
  .br-pager-btn,.br-pager-num{ transition:none !important; }
}
"""

# 网络版书库页 + 离线/网络阅读页共用的右侧固定滚动按钮。
# position:fixed 让按钮相对视口定位，页面上下滚动时不会跟着移动。
SCROLL_NAV_CSS = r"""
.br-scroll-nav {
  position: fixed; right: 16px; top: 50%; transform: translateY(-50%);
  display: flex; flex-direction: column; gap: 8px; z-index: 8000;
}
.br-scroll-btn {
  width: 38px; height: 38px; border-radius: 50%; cursor: pointer;
  display: flex; align-items: center; justify-content: center;
  font-size: 18px; line-height: 1; font-weight: 600;
  color: var(--reader-text, var(--br-page-fg, #222));
  background: var(--reader-bg, var(--br-page-bg, #fff));
  border: 1px solid rgba(128,128,128,.38);
  box-shadow: 0 2px 10px rgba(0,0,0,.16);
  opacity: .88; transition: opacity .15s, transform .15s, background .15s;
  padding: 0; -webkit-appearance: none; appearance: none;
}
.br-scroll-btn:hover { opacity: 1; transform: scale(1.06); }
.br-scroll-btn:active { transform: scale(.96); }
.br-scroll-btn:focus-visible { outline: 2px solid var(--br-accent, #4f7cff); outline-offset: 2px; }
@media (max-width: 768px) {
  /* 手机端去顶部/去底部保持在右侧垂直中部：原先下移到底导航上方会与
     章节/书签按钮(bottom nav+56px)和进度条互相遮挡。中部不与底部控件冲突，
     且 z-index 降到弹窗(3100)之下，打开目录/设置时不会再浮在弹窗之上。 */
  .br-scroll-nav { right: 8px; top: 50%; bottom: auto; transform: translateY(-50%); gap: 6px; z-index: 2500; }
  .br-scroll-btn { position:relative; width: 38px; height: 38px; font-size: 16px; }
  .br-scroll-btn::after { content:''; position:absolute; left:50%; top:50%; width:44px; height:44px; transform:translate(-50%,-50%); }
}
@media (max-width: 640px) {
  .br-scroll-nav { right: 8px; }
  .br-scroll-btn { width: 34px; height: 34px; font-size: 16px; }
}
"""

SCROLL_NAV_HTML = r"""
<div class="br-scroll-nav" aria-label="页面滚动 / Page scroll">
  <button type="button" class="br-scroll-btn" id="brScrollTopBtn" title="回到顶部 / Top" aria-label="回到顶部">↑</button>
  <button type="button" class="br-scroll-btn" id="brScrollBottomBtn" title="去底部 / Bottom" aria-label="去底部">↓</button>
</div>
"""

SCROLL_NAV_JS = r"""
(function(){
  function scrollHost(){
    var candidates = [];
    var offline = document.getElementById('offlineReader');
    if (offline && offline.classList && offline.classList.contains('open')) candidates.push(offline);
    var sync = document.querySelector('.br-sync-list');
    if (sync && sync.offsetParent !== null) candidates.push(sync);
    var page = document.querySelector('.page.active .page-content') || document.querySelector('.page-content');
    if (page) candidates.push(page);
    var content = document.getElementById('content');
    if (content) candidates.push(content);
    for (var i = 0; i < candidates.length; i++) {
      var el = candidates[i];
      var st = window.getComputedStyle(el);
      if ((st.overflowY === 'auto' || st.overflowY === 'scroll') && el.scrollHeight > el.clientHeight + 2) return el;
    }
    return null;
  }
  function go(to){
    /* 书库页的离线阅读器可能是 iframe，优先滚动 iframe 内部文档 */
    var iframe = document.querySelector('.br-portal-offline-reader iframe, #offlineReader iframe');
    if (iframe) {
      try {
        var iw = iframe.contentWindow;
        var idoc = iframe.contentDocument;
        var iel = idoc && (idoc.scrollingElement || idoc.body);
        if (iw) {
          iw.scrollTo({ top: to === 'top' ? 0 : (iel ? iel.scrollHeight : 1e9), behavior: 'smooth' });
          return;
        }
      } catch(e) {}
    }
    var el = scrollHost();
    if (el) {
      el.scrollTo({ top: to === 'top' ? 0 : el.scrollHeight, behavior: 'smooth' });
    } else {
      var doc = document.documentElement || document.body;
      window.scrollTo({ top: to === 'top' ? 0 : doc.scrollHeight, behavior: 'smooth' });
    }
  }
  function bind(){
    var top = document.getElementById('brScrollTopBtn');
    var bottom = document.getElementById('brScrollBottomBtn');
    if (top) top.addEventListener('click', function(){ go('top'); });
    if (bottom) bottom.addEventListener('click', function(){ go('bottom'); });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', bind);
  else bind();
})();
"""

# 统一运行时：网络版 / 离线版共用同一份 URL、密钥与 API 地址逻辑。
# 上层组件只调用 window.BRAppRuntime，不再散落判断 location.protocol / OFFLINE。
APP_RUNTIME_JS = r"""
(function () {
  'use strict';
  var KEY_STORE = 'br_api_secret', BACK_STORE = 'br_backend_override';
  function safe(fn) { try { return fn(); } catch (e) { return null; } }
  function isFile() { return location.protocol === 'file:'; }
  function key() {
    return safe(function () { return localStorage.getItem(KEY_STORE); }) ||
      window.__BR_BOOT_SECRET__ || '';
  }
  function defaultBackend() {
    return window.__BR_DEFAULT_BACKEND__ || 'http://127.0.0.1:54321';
  }
  function backend() {
    var override = safe(function () { return localStorage.getItem(BACK_STORE); });
    var base = override || (isFile() ? defaultBackend() : location.origin);
    return String(base || '').replace(/\/+$/, '');
  }
  function withKey(url) {
    var k = key();
    return k ? url + (url.indexOf('?') >= 0 ? '&' : '?') + 'key=' + encodeURIComponent(k) : url;
  }
  function apiHeaders() {
    var h = { 'Content-Type': 'application/json' };
    var k = key();
    if (k) { h['X-API-Key'] = k; }
    return h;
  }
  function apiUrl(path) { return backend() + (path.charAt(0) === '/' ? path : '/' + path); }
  function readerUrl(bookKey) {
    if (!bookKey) { return ''; }
    if (isFile()) {
      var suffix = key() ? '&key=' + encodeURIComponent(key()) : '';
      return backend() + '/reader?book=' + encodeURIComponent(bookKey) + suffix;
    }
    return withKey('/reader?book=' + encodeURIComponent(bookKey));
  }
  function libraryUrl() {
    if (isFile()) { return location.href.split('?')[0].split('#')[0]; }
    return withKey('/');
  }
  window.BRAppRuntime = {
    isFile: isFile,
    key: key,
    backend: backend,
    withKey: withKey,
    apiHeaders: apiHeaders,
    apiUrl: apiUrl,
    readerUrl: readerUrl,
    libraryUrl: libraryUrl
  };
})();
"""

# 数据适配层：上层 UI 只调用 BRDataSource，不再直接使用 fetch / IndexedDB 细节。
DATA_SOURCE_JS = r"""
(function () {
  'use strict';
  var rt = window.BRAppRuntime;
  var DB_NAME = 'br_offline_books', STORE = 'books', HISTORY_KEY = 'readingHistory';

  function jsonFetch(url, options) {
    return fetch(url, options).then(function (r) {
      if (!r.ok) { throw new Error('HTTP ' + r.status); }
      return r.json();
    });
  }
  function openDB() {
    return new Promise(function (resolve, reject) {
      if (!window.indexedDB) { reject(new Error('no-idb')); return; }
      var req = indexedDB.open(DB_NAME, 3);
      req.onupgradeneeded = function () {
        var db = req.result;
        if (!db.objectStoreNames.contains(STORE)) { db.createObjectStore(STORE, { keyPath: 'id' }); }
      };
      req.onsuccess = function () { resolve(req.result); };
      req.onerror = function () { reject(req.error); };
    });
  }
  function txDone(tx) {
    return new Promise(function (resolve) {
      tx.oncomplete = function () { resolve(true); };
      tx.onerror = function () { resolve(false); };
    });
  }

  var HttpDataSource = {
    health: function () {
      return jsonFetch(rt.apiUrl('/health_check'), { cache: 'no-store' })
        .then(function (d) { return !!(d && d.status === 'ok'); })
        .catch(function () { return false; });
    },
    /* 完整健康信息：供打开书籍遮罩判断是否在批量去重；失败时返回空对象。 */
    healthInfo: function () {
      return jsonFetch(rt.apiUrl('/health_check'), { cache: 'no-store' })
        .catch(function () { return {}; });
    },
    listBooks: function (page, pageSize, keyword, filters, sort, headerSortState, authorName) {
      var url = rt.apiUrl('/api/portal/books') + '?page=' + encodeURIComponent(page) +
        '&page_size=' + encodeURIComponent(pageSize) +
        (keyword ? '&q=' + encodeURIComponent(keyword) : '');
      /* 表头排序走后端全库 ORDER BY + 分页（与 Python 端书库一致），不只对当前页排。*/
      var hs = headerSortState || {};
      if (hs.column && ['title', 'author', 'format', 'size', 'tags', 'progress', 'add_date'].indexOf(hs.column) >= 0) {
        var colMap = {
          title: 'title', author: 'author', format: 'format', size: 'file_size',
          tags: 'categories', progress: 'reading_progress', add_date: 'add_date'
        };
        url += '&sort=' + encodeURIComponent(colMap[hs.column]) +
          '&order=' + (hs.reverse === false ? 'asc' : 'desc');
      } else if (sort && ['title', 'author', 'add_date', 'file_size', 'pinyin', 'format'].indexOf(sort) >= 0) {
        url += '&sort=' + encodeURIComponent(sort) +
          '&order=' + (sort === 'title' || sort === 'author' || sort === 'pinyin' ? 'asc' : 'desc');
      }
      var f = filters || {};
      if (authorName === '__unknown__') { url += '&no_author=1'; }
      else if (authorName) { url += '&author=' + encodeURIComponent(authorName); }
      (f.categories || []).forEach(function (name) { url += '&categories=' + encodeURIComponent(name); });
      var flags = [
        ['no_author', f.author === 'no'], ['has_author', f.author === 'has'],
        ['no_tags', f.tags === 'no'], ['has_tags', f.tags === 'has'],
        ['no_file', f.file === 'no'], ['file_exists', f.file === 'has'],
        ['no_pinyin', f.pinyin === 'no'], ['has_pinyin', f.pinyin === 'has']
      ];
      flags.forEach(function (item) { if (item[1]) { url += '&' + item[0] + '=1'; } });
      if (f.size_min) { url += '&size_min=' + encodeURIComponent(f.size_min); }
      if (f.size_max) { url += '&size_max=' + encodeURIComponent(f.size_max); }
      if (f.title_len_min) { url += '&title_len_min=' + encodeURIComponent(f.title_len_min); }
      if (f.title_len_max) { url += '&title_len_max=' + encodeURIComponent(f.title_len_max); }
      if (f.added_after) { url += '&added_after=' + encodeURIComponent(f.added_after); }
      if (f.added_before) { url += '&added_before=' + encodeURIComponent(f.added_before); }
      return jsonFetch(rt.withKey(url), { headers: rt.apiHeaders(), cache: 'no-store' });
    },
    distinctCategories: function () {
      var url = rt.apiUrl('/api/distinct?collection=books&field=categories');
      return jsonFetch(rt.withKey(url), { headers: rt.apiHeaders(), cache: 'no-store' });
    },
    bookIndex: function () {
      return jsonFetch(rt.withKey(rt.apiUrl('/api/portal/books/index')), {
        headers: rt.apiHeaders(), cache: 'no-store'
      });
    },
    downloadBook: function (bookKey) {
      var url = rt.withKey(rt.apiUrl('/download_book') + '?book=' + encodeURIComponent(bookKey));
      return fetch(url, { headers: rt.apiHeaders(), cache: 'no-store' }).then(function (r) {
        if (!r.ok) { throw new Error('HTTP ' + r.status); }
        return r.blob().then(function (blob) {
          return { blob: blob, cd: r.headers.get('Content-Disposition') || '' };
        });
      });
    },
    uploadBook: function (blob, fileName, title) {
      var h = {
        'Content-Type': 'application/octet-stream',
        'X-File-Name': encodeURIComponent(fileName),
        'X-File-Title': encodeURIComponent(title || fileName.replace(/\.[^.]+$/, ''))
      };
      var k = rt.key();
      if (k) { h['X-API-Key'] = k; }
      var url = rt.withKey(rt.apiUrl('/api/upload_book'));
      return jsonFetch(url, { method: 'POST', headers: h, body: blob, cache: 'no-store' });
    }
  };

  /* books store 每条记录内嵌完整 html 正文与 blob，getAll() 会全部结构化克隆进内存。
     本地书列表只读精简字段，却在每次切 tab 时重复全量读取，书库越大越卡。
     这里缓存读取结果：同一会话内只在首次/写入后读一次，其余命中缓存。 */
  var booksCache = null;
  var LocalDataSource = {
    openDB: openDB,
    invalidateBooks: function () { booksCache = null; },
    listBooks: function () {
      if (booksCache) { return booksCache; }
      booksCache = openDB().then(function (db) {
        return new Promise(function (resolve) {
          var tx = db.transaction(STORE, 'readonly');
          var req = tx.objectStore(STORE).getAll();
          req.onsuccess = function () { db.close(); resolve(req.result || []); };
          req.onerror = function () { db.close(); resolve([]); };
        });
      }).catch(function (e) { booksCache = null; return []; });
      return booksCache;
    },
    getBook: function (key) {
      return openDB().then(function (db) {
        return new Promise(function (resolve) {
          var req = db.transaction(STORE, 'readonly').objectStore(STORE).get(key);
          req.onsuccess = function () { db.close(); resolve(req.result || null); };
          req.onerror = function () { db.close(); resolve(null); };
        });
      }).catch(function () { return null; });
    },
    saveBook: function (record) {
      return openDB().then(function (db) {
        var tx = db.transaction(STORE, 'readwrite');
        tx.objectStore(STORE).put(record);
        return txDone(tx).then(function (ok) { db.close(); return ok; });
      }).catch(function () { return false; }).then(function (ok) {
        if (ok) { booksCache = null; }
        return ok;
      });
    },
    history: function () {
      try { return JSON.parse(localStorage.getItem(HISTORY_KEY) || '[]'); } catch (e) { return []; }
    },
    saveHistory: function (items) {
      try { localStorage.setItem(HISTORY_KEY, JSON.stringify(items || [])); return true; }
      catch (e) { return false; }
    },
    deleteHistory: function (keys) {
      var list = Object.keys(keys || {}).filter(function (k) { return !!k; });
      if (!list.length) { return false; }
      var remain = this.history().filter(function (h) {
        var k = String(h.bookId || h.id || '');
        return list.indexOf(k) < 0;
      });
      return this.saveHistory(remain);
    },
    clearHistory: function () {
      return this.saveHistory([]);
    }
  };

  window.BRDataSource = { http: HttpDataSource, local: LocalDataSource };
})();
"""

# 统一 App Shell：书库视图与阅读视图容器。阅读器旧页面暂时用 iframe 承载，
# 后续 Phase 3 再把阅读功能逐个搬进统一壳，保证功能不丢失。
APP_SHELL_CSS = r"""
.app-view { display: none; }
.app-view.active { display: block; }
#appReaderView {
  position: fixed; inset: 0; z-index: 5000;
  background: var(--br-page-bg, #fff);
}
#appReaderFrame { width: 100%; height: 100%; border: 0; display: block; }
/* 书库按钮与翻页模式按钮使用同一套透明背景 / hover 变色 */
#appReaderBackBtn {
  position: fixed; left: 14px; top: 50%; transform: translateY(-50%);
  z-index: 5200; padding: 8px 16px; border-radius: 20px; cursor: pointer;
  color: var(--reader-text, var(--br-page-fg, #222)); background: transparent;
  border: 1px solid rgba(128,128,128,.3); box-shadow: 0 2px 5px rgba(0,0,0,.1);
  transition: all .2s;
}
#appReaderBackBtn:hover {
  background: rgba(255,255,255,.9); color: #000;
  transform: translateY(-50%) scale(1.05);
}
#appPanelBackdrop { position: absolute; inset: 0; z-index: 5203; background: rgba(0,0,0,.28); }
#appPanelBackdrop[hidden] { display: none; }
.br-app-toolbar {
  position: absolute; left: 50%; top: 12px; transform: translateX(-50%);
  z-index: 5204; display: flex; gap: 6px; padding: 6px 8px; border-radius: 24px;
  background: var(--br-card-bg, #fff); border: 1px solid rgba(128,128,128,.35);
  box-shadow: 0 3px 14px rgba(0,0,0,.2); max-width: calc(100vw - 90px); overflow-x: auto;
}
.br-app-toolbar button {
  cursor: pointer; white-space: nowrap; padding: 5px 10px; border-radius: 16px;
  border: 1px solid rgba(128,128,128,.25); background: transparent;
  color: var(--br-page-fg, #222); font-size: 13px;
}
.br-app-toolbar button:hover { background: rgba(128,128,128,.12); }
/* 顶部菜单栏自动收缩：2 秒无操作后收成圆点，点圆点展开，点外部收起 */
.br-app-toolbar { transition: opacity .18s ease, transform .18s ease; }
html.br-toolbar-collapsed .br-app-toolbar {
  opacity: 0; transform: translateX(-50%) translateY(-14px);
  pointer-events: none;
}
#appToolbarToggle {
  position: absolute; left: 14px; top: 12px; transform: none;
  z-index: 5206; width: 30px; height: 30px; border-radius: 50%;
  display: none; align-items: center; justify-content: center;
  border: 1px solid rgba(128,128,128,.3); background: transparent;
  color: var(--reader-text, var(--br-page-fg, #222)); cursor: pointer;
  font-size: 16px; line-height: 1; box-shadow: 0 2px 5px rgba(0,0,0,.1);
  transition: all .2s;
}
#appToolbarToggle:hover {
  background: rgba(255,255,255,.9); color: #000; transform: scale(1.05);
}
html.br-toolbar-collapsed #appToolbarToggle { display: flex; }
/* 全屏设置页自带返回按钮，隐藏外壳收起菜单圆点与顶栏，避免遮挡返回箭头 */
html.br-settings-open #appToolbarToggle,
html.br-settings-open .br-app-toolbar,
html.br-settings-open #appReaderBackBtn { display: none !important; }
/* 启用旧版工具栏时隐藏统一外壳顶栏，避免两套工具栏叠加遮挡 */
html.br-legacy-toolbar-on body.app-reader-active .br-app-toolbar,
html.br-legacy-toolbar-on body.app-reader-active #appToolbarToggle { display: none !important; }
html.br-legacy-toolbar-on body.app-reader-active .br-app-settings { top: 180px; }
html.br-boss-mode #appToolbarToggle,
html.br-startup-locked #appToolbarToggle { display: none !important; }
.br-app-settings {
  position: absolute; right: 16px; top: 58px; z-index: 5205;
  width: 260px; padding: 14px; border-radius: 12px;
  background: var(--br-card-bg, #fff); color: var(--br-page-fg, #222);
  border: 1px solid rgba(128,128,128,.35); box-shadow: 0 6px 24px rgba(0,0,0,.24);
}
.br-app-settings[hidden] { display: none; }
.br-app-settings h3 { margin: 0 0 10px; font-size: 15px; }
.br-app-settings .br-app-setting-row { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }
.br-app-settings button { cursor: pointer; padding: 5px 9px; border-radius: 8px; border: 1px solid rgba(128,128,128,.3); background: transparent; color: inherit; }
.br-app-settings button.active { background: rgba(79,172,254,.22); border-color: rgba(79,172,254,.65); }
/* 主题下拉：鼠标悬停或键盘焦点落在哪个主题上就实时预览（确认才保存） */
.br-theme-picker { position: relative; display: flex; align-items: center; gap: 8px; margin-bottom: 10px; font-size: 13px; }
.br-theme-picker > label { white-space: nowrap; }
.br-theme-native { display: none !important; }
.br-theme-trigger { flex: 1; min-width: 0; display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 6px 10px; font-size: 13px; text-align: left; }
.br-theme-trigger::after { content: '▾'; opacity: .7; font-size: 12px; }
.br-theme-list { position: absolute; left: 0; right: 0; top: calc(100% + 4px); z-index: 5300; max-height: min(280px, 50vh); overflow-y: auto; padding: 4px; border-radius: 10px; border: 1px solid rgba(128,128,128,.35); background: var(--br-card-bg, #fff); color: var(--br-page-fg, #222); box-shadow: 0 8px 24px rgba(0,0,0,.22); }
.br-theme-list[hidden] { display: none; }
.br-app-settings .br-theme-option { display: flex; align-items: center; gap: 8px; width: 100%; padding: 6px 9px; border: 0; border-radius: 7px; background: transparent; color: inherit; font-size: 13px; text-align: left; }
.br-app-settings .br-theme-option:hover, .br-app-settings .br-theme-option:focus, .br-app-settings .br-theme-option.active { background: rgba(79,172,254,.2); border: 0; outline: none; }
.br-theme-swatch { width: 18px; height: 18px; flex: 0 0 auto; border-radius: 4px; border: 1px solid rgba(128,128,128,.45); }
.br-app-progress-sync-settings { margin-top: 10px; padding-top: 10px; border-top: 1px solid rgba(128,128,128,.25); }
.br-app-progress-sync-settings[hidden] { display: none; }
.br-app-setting-line { display: flex; align-items: center; justify-content: space-between; gap: 10px; min-height: 30px; font-size: 13px; }
.br-app-setting-line > span:last-child { color: var(--br-accent, #4f7cff); text-align: right; word-break: break-all; }
.br-app-setting-line select { max-width: 120px; padding: 4px 6px; border-radius: 8px; border: 1px solid rgba(128,128,128,.3); background: transparent; color: inherit; }
#appTocPanel { left: 16px; right: auto; width: 300px; max-height: calc(100vh - 90px); overflow-y: auto; }
#appTocPanel input { width: 100%; padding: 6px 8px; margin-bottom: 8px; border-radius: 8px; border: 1px solid rgba(128,128,128,.3); background: transparent; color: inherit; }
#appTocList { list-style: none; padding: 0; margin: 0; }
#appTocList li { padding: 6px 8px; cursor: pointer; border-radius: 6px; font-size: 13px; }
#appTocList li:hover { background: rgba(128,128,128,.12); }
#appTocList li.h2 { padding-left: 18px; }
#appTocList li.h3 { padding-left: 30px; }
#appSearchPanel { right: 16px; left: auto; width: 360px; max-height: calc(100vh - 90px); overflow-y: auto; }
#appSearchPanel input { width: 100%; padding: 6px 8px; margin-bottom: 8px; border-radius: 8px; border: 1px solid rgba(128,128,128,.3); background: transparent; color: inherit; }
#appSearchList { list-style: none; padding: 0; margin: 0; }
#appSearchList li { padding: 6px 8px; cursor: pointer; border-radius: 6px; font-size: 13px; line-height: 1.5; }
#appSearchList li:hover { background: rgba(128,128,128,.12); }
#appBookmarkPanel, #appNotePanel, #appHighlightPanel, #appVocabPanel, #appSpeechPanel, #appProgressPanel, #appViewModePanel, #appJumpPanel, #appUnlockPanel { right: 16px; left: auto; width: 360px; max-height: calc(100vh - 90px); overflow-y: auto; }
#appNotePanel textarea, #appVocabPanel input, #appSpeechPanel select, #appProgressPanel input, #appJumpPanel input, #appUnlockPanel input, #appThemeSelect { width: 100%; box-sizing: border-box; padding: 6px 8px; margin-bottom: 8px; border-radius: 8px; border: 1px solid rgba(128,128,128,.3); background: transparent; color: inherit; resize: vertical; }
#appSpeechPanel input[type="range"] { width: 100%; }
#appSpeechStatus { min-height: 18px; margin-bottom: 8px; font-size: 12px; opacity: .75; }
#appProgressTrack { height: 8px; border-radius: 6px; background: rgba(128,128,128,.2); overflow: hidden; margin-bottom: 6px; }
#appProgressFill { height: 100%; width: 0; background: #4facfe; transition: width .2s ease; }
#appProgressMeta { margin-bottom: 8px; font-size: 12px; opacity: .75; }
#appToast { position: absolute; left: 50%; bottom: 24px; transform: translateX(-50%); z-index: 5300; padding: 8px 14px; border-radius: 10px; background: rgba(20,20,20,.88); color: #fff; font-size: 13px; pointer-events: none; }
#appToast[hidden] { display: none; }
.app-annotation-list { list-style: none; padding: 0; margin: 0 0 8px; }
.app-annotation-list li { position: relative; padding: 7px 28px 7px 8px; cursor: pointer; border-radius: 6px; font-size: 13px; line-height: 1.5; border-bottom: 1px solid rgba(128,128,128,.12); }
.app-annotation-list li:hover { background: rgba(128,128,128,.12); }
.app-annotation-list .app-annotation-title { font-weight: 600; }
.app-annotation-list .app-annotation-quote { margin-top: 3px; opacity: .75; font-size: 12px; }
.app-annotation-list .app-annotation-meta { margin-top: 3px; opacity: .6; font-size: 11px; }
.app-annotation-list .app-annotation-delete { position: absolute; right: 6px; top: 6px; border: 0; padding: 1px 6px; font-size: 16px; line-height: 1.2; }
/* 阅读 iframe 顶到页面顶端：不留下外壳背景色的空白条，菜单/圆点悬浮在正文上 */
#appReaderFrame { padding-top: 0; }
body.app-reader-active .br-scroll-nav { display: none; }
.br-app-settings { animation: brPanelIn .14s ease-out; }
@keyframes brPanelIn { from { opacity: 0; transform: translateY(-6px); } to { opacity: 1; transform: translateY(0); } }
/* 老板键：阅读器进入百度伪装页时，外壳的菜单/书库按钮/面板一并隐藏 */
html.br-boss-mode #appReaderToolbar,
html.br-boss-mode #appReaderBackBtn,
html.br-boss-mode .br-app-settings,
html.br-boss-mode #appPanelBackdrop,
html.br-boss-mode .br-scroll-nav { display: none !important; }
html.br-boss-mode #appReaderFrame { padding-top: 0 !important; }
@media (max-width: 720px) {
  .br-app-toolbar { left: 8px; right: 8px; transform: none; max-width: none; justify-content: flex-start; }
  .br-app-toolbar button { padding: 5px 8px; font-size: 12px; }
  /* 菜单圆点移到右上角，避开左上角的章节标题与 iframe 状态徽标 */
  #appToolbarToggle { left: auto; right: 12px; top: 10px; }
  /* 手机端阅读器自带底部导航「书库」入口，外壳返回按钮会与左下角「🔒 锁屏」
     及设置页「返回书库」重叠，故隐藏 */
  #appReaderBackBtn { display: none !important; }
  .br-app-settings, #appTocPanel, #appSearchPanel,
  #appBookmarkPanel, #appNotePanel, #appHighlightPanel, #appVocabPanel,
  #appSpeechPanel, #appProgressPanel, #appViewModePanel, #appJumpPanel,
  #appUnlockPanel { left: 8px !important; right: 8px !important; width: auto !important; top: 58px; max-height: calc(100vh - 120px); }
}

/* 打开书籍前的全屏遮罩：后端动态 reader 首次生成可能要数秒，先给出明确反馈。 */
#brLoadingMask { position: fixed; inset: 0; z-index: 99999; display: none; align-items: center; justify-content: center; background: rgba(16,20,34,.55); backdrop-filter: blur(4px); -webkit-backdrop-filter: blur(4px); color: #fff; }
.br-loading-card { display: flex; flex-direction: column; align-items: center; gap: 14px; padding: 28px 34px; max-width: 84vw; border-radius: 16px; background: rgba(26,30,46,.94); box-shadow: 0 18px 48px rgba(0,0,0,.38); }
.br-loading-spinner { width: 40px; height: 40px; border-radius: 50%; border: 3px solid rgba(255,255,255,.22); border-top-color: #4f7cff; animation: brLoadingSpin .8s linear infinite; }
.br-loading-text { font-size: 14px; line-height: 1.5; text-align: center; }
@keyframes brLoadingSpin { to { transform: rotate(360deg); } }
"""

APP_ROUTER_JS = r"""
(function () {
  'use strict';
  var current = 'library', currentSrc = '';
  /* 标签页标题：阅读视图显示书名，书库视图恢复门户标题。
     TITLE_GUARD_JS 通过 __BR_SET_REAL_TITLE__ 同步真实标题，
     保证切走/切回标签后仍是当前视图的名字，而不是初始的“书库”。 */
  var baseTitle = document.title || '';
  function setAppTitle(title) {
    var t = String(title || '') || baseTitle;
    try {
      if (window.__BR_SET_REAL_TITLE__) { window.__BR_SET_REAL_TITLE__(t); }
      else { document.title = t; }
    } catch (e) { document.title = t; }
  }
  function bookTitle(bookKey, hint) {
    var t = String(hint || '').trim();
    if (!t && bookKey) {
      var list = window.__BR_OFFLINE_BOOKS__ || [];
      for (var i = 0; i < list.length; i++) {
        var b = list[i];
        if (b && String(b.book_key || '') === String(bookKey)) {
          t = String(b.title || b.novel_title || b.name || '').trim();
          break;
        }
      }
    }
    return t;
  }
  function syncTitleFromFrame() {
    if (current !== 'reader') return;
    var frame = document.getElementById('appReaderFrame');
    try {
      var d = frame && frame.contentDocument;
      var t = d && d.title ? String(d.title) : '';
      if (!t || /百度一下/.test(t)) return;
      t = t.replace(/\s*-\s*(浏览器阅读器|Browser Reader)\s*$/i, '').trim();
      if (t) setAppTitle(t + ' - 浏览器阅读器');
    } catch (e) {}
  }
  function params() {
    var out = {};
    new URLSearchParams(location.search).forEach(function (v, k) { out[k] = v; });
    var hash = String(location.hash || '').replace(/^#\/?/, '');
    if (hash) { new URLSearchParams(hash).forEach(function (v, k) { out[k] = v; }); }
    return out;
  }
  function updateUrl(view, book, src, push) {
    if (location.protocol === 'file:') {
      var h = '#view=' + encodeURIComponent(view);
      if (book) { h += '&book=' + encodeURIComponent(book); }
      if (src) { h += '&src=' + encodeURIComponent(src); }
      if (push) { location.hash = h; }
      else {
        try { history.replaceState(null, '', location.pathname + h); }
        catch (e) { location.hash = h; }
      }
      return;
    }
    var p = new URLSearchParams(location.search);
    p.set('view', view);
    if (book) { p.set('book', book); } else { p.delete('book'); }
    if (src) { p.set('src', src); } else { p.delete('src'); }
    var url = location.pathname + '?' + p.toString();
    if (push) { history.pushState(null, '', url); }
    else { history.replaceState(null, '', url); }
  }
  /* 显式同步阅读视图的界面状态，不单纯依赖 body class：
     工具栏(.br-app-toolbar)在阅读视图必须可见，右下角滚动导航(.br-scroll-nav)
     在阅读视图必须隐藏。个别浏览器在 iframe 加载/整页刷新后 body class 与
     视图状态可能短暂不同步，表现为“进入阅读后顶部菜单消失、只剩返回按钮和
     右侧滚动按钮”，这里用 inline style 兜底，确保状态一致。 */
  function syncReaderChrome(inReader) {
    var toolbar = document.getElementById('appReaderToolbar');
    var back = document.getElementById('appReaderBackBtn');
    var scrollNav = document.querySelector('.br-scroll-nav');
    var lib = document.getElementById('appLibraryView');
    var reader = document.getElementById('appReaderView');
    /* 视图容器也用 inline style 同步：截图里出现“URL 已是 #view=library 但
       阅读 iframe 仍可见、工具栏却消失”的矛盾态，即 .active class 与
       app-reader-active 脱节。直接控制 display 保证二者严格一致。 */
    if (reader) { reader.style.display = inReader ? 'block' : 'none'; }
    if (lib) { lib.style.display = inReader ? 'none' : 'block'; }
    if (toolbar) { toolbar.style.display = inReader ? 'flex' : 'none'; }
    if (back) { back.style.display = inReader ? 'block' : 'none'; }
    if (scrollNav) { scrollNav.style.display = inReader ? 'none' : 'flex'; }
    if (inReader) { if (reader) { reader.classList.add('active'); } if (lib) { lib.classList.remove('active'); } }
    else { if (reader) { reader.classList.remove('active'); } if (lib) { lib.classList.add('active'); } }
    document.body.classList.toggle('app-reader-active', !!inReader);
  }
  /* 顶部菜单栏自动收缩：进入阅读页 2 秒后收成圆点；点圆点展开，点外部收起。 */
  var toolbarCollapseTimer = null;
  function setToolbarCollapsed(collapsed) {
    if (current !== 'reader') { collapsed = false; }
    document.documentElement.classList.toggle('br-toolbar-collapsed', !!collapsed);
  }
  function scheduleToolbarCollapse() {
    if (toolbarCollapseTimer) { clearTimeout(toolbarCollapseTimer); toolbarCollapseTimer = null; }
    if (current !== 'reader') { setToolbarCollapsed(false); return; }
    toolbarCollapseTimer = setTimeout(function () {
      toolbarCollapseTimer = null;
      if (current === 'reader') { setToolbarCollapsed(true); }
    }, 2000);
  }
  function showLibrary(push) {
    current = 'library';
    document.documentElement.classList.remove('br-settings-open');
    if (toolbarCollapseTimer) { clearTimeout(toolbarCollapseTimer); toolbarCollapseTimer = null; }
    setToolbarCollapsed(false);
    currentSrc = '';
    syncReaderChrome(false);
    hideAllAppPanels();
    setAppTitle(baseTitle);
    updateUrl('library', '', '', push !== false);
  }
  function showReader(bookKey, src, push, titleHint) {
    if (!bookKey && !src) { return; }
    current = 'reader';
    currentSrc = src || currentSrc;
    var frame = document.getElementById('appReaderFrame');
    syncReaderChrome(true);
    if (frame) {
      var name = bookTitle(bookKey, titleHint);
      if (name) { setAppTitle(name + ' - 浏览器阅读器'); }
      if (!frame.__brTitleBound) {
        frame.__brTitleBound = true;
        frame.addEventListener('load', syncTitleFromFrame);
      }
      if (!frame.__brLegacyBound) {
        frame.__brLegacyBound = true;
        frame.addEventListener('load', function () {
          if (document.documentElement.classList.contains('br-legacy-toolbar-on')) {
            setTimeout(function () { sendReaderAction('legacyToolbar', '', { active: true }); }, 150);
          }
        });
      }
      frame.src = currentSrc || window.BRAppRuntime.readerUrl(bookKey);
    }
    updateUrl('reader', bookKey, currentSrc, push !== false);
    /* iframe 加载 / hashchange 可能在下一帧回退状态，延迟再确认一次 */
    setTimeout(function () {
      if (current === 'reader') { syncReaderChrome(true); }
    }, 0);
    setTimeout(function () {
      if (current === 'reader') { syncReaderChrome(true); }
    }, 300);
    scheduleToolbarCollapse();
  }
  /* 设置页用 #settings 作为 hash；它不是阅读路由，APP_ROUTER 必须忽略，
     否则 hashchange → start() 会把它当成「非阅读」而调用 showLibrary()，
     把刚打开的设置面板立刻关掉（表现为点设置按钮页面一闪）。 */
  function isSettingsHash() {
    var h = String(location.hash || '');
    return h === '#settings' || h === '#/settings' || h.indexOf('#settings&') === 0;
  }
  function start() {
    if (isSettingsHash()) { return current === 'reader'; }
    var p = params();
    if (p.view === 'reader' || p.book) {
      /* 旧缓存曾把书名写进 book 参数；这类 key 后端无法识别，
         刷新到错误 URL 时直接回书库，避免再次落到 404 页面。 */
      if (p.book && !/^[0-9a-f]{20}$/i.test(String(p.book).trim()) &&
          !(p.src || currentSrc)) {
        showLibrary(false);
        return false;
      }
      showReader(p.book || '', p.src || currentSrc, false);
      return true;
    }
    showLibrary(false);
    return false;
  }
  window.addEventListener('popstate', function () { if (!isSettingsHash()) { start(); } });
  window.addEventListener('hashchange', function () { if (!isSettingsHash()) { start(); } });
  /* 兜底：以顶层 URL hash 为唯一真相校正视图状态。
     file:// 下 iframe 是独立 origin，父页面读 contentWindow.location.href 会抛
     SecurityError（实测），无法探测 iframe 内部导航；postMessage 超时也不能作为
     “已离开阅读页”的依据（旧版阅读页不会应答，会误伤）。因此这里只根据顶层
     hash 判断：URL 已是 library 视图时，确保书库可见、阅读视图与工具栏隐藏，
     消除“URL=#view=library 但正文仍显示”的脱节态。 */
  function reconcileViewFromHash() {
    if (isSettingsHash()) { return; } /* 设置页不是阅读路由，勿按其 hash 校正视图 */
    var p = params();
    var wantReader = (p.view === 'reader' || !!p.book);
    if (wantReader && current !== 'reader') { showReader(p.book || '', p.src || currentSrc, false); }
    else if (!wantReader && current !== 'library') { showLibrary(false); }
    else { syncReaderChrome(wantReader); }
  }
  window.addEventListener('DOMContentLoaded', function () {
    setTimeout(reconcileViewFromHash, 50);
    setTimeout(reconcileViewFromHash, 400);
    /* 低频兜底轮询：仅当 hash 与视图状态不一致才动作，正常时不改 DOM。
       覆盖 replaceState 改 hash 不触发 hashchange、或 iframe 导航导致状态脱节。 */
    setInterval(function () {
      var p = params();
      var wantReader = (p.view === 'reader' || !!p.book);
      var readerView = document.getElementById('appReaderView');
      var actuallyReader = !!(readerView && readerView.classList.contains('active') &&
        getComputedStyle(readerView).display !== 'none');
      if (wantReader !== actuallyReader) { reconcileViewFromHash(); }
    }, 700);
  });
  var tocItems = [];
  function requestToc() {
    var frame = document.getElementById('appReaderFrame');
    if (frame && frame.contentWindow) {
      frame.contentWindow.postMessage({ source: 'br-app-shell', action: 'toc-request' }, '*');
    }
  }
  function applyTocFilter() {
    var list = document.getElementById('appTocList');
    var input = document.getElementById('appTocSearch');
    var count = document.getElementById('appTocCount');
    if (!list) { return 0; }
    var q = input ? input.value.trim().toLowerCase() : '';
    var shown = 0;
    Array.prototype.forEach.call(list.children, function (li) {
      var hit = !q || li.textContent.toLowerCase().indexOf(q) >= 0;
      li.style.display = hit ? '' : 'none';
      if (hit) { shown++; }
    });
    if (count) { count.textContent = q ? ('匹配 ' + shown + ' / ' + tocItems.length + ' 章') : ('共 ' + tocItems.length + ' 章'); }
    return shown;
  }
  function renderToc(items) {
    tocItems = items || [];
    var list = document.getElementById('appTocList');
    if (!list) { return; }
    list.innerHTML = '';
    tocItems.forEach(function (item, index) {
      var li = document.createElement('li');
      li.className = item.tag || '';
      li.textContent = item.title || ('章节 ' + (index + 1));
      li.setAttribute('data-index', String(index));
      li.addEventListener('click', function () {
        sendReaderAction('toc-jump', String(index));
      });
      list.appendChild(li);
    });
    applyTocFilter();
  }
  function renderSearchResults(items) {
    var list = document.getElementById('appSearchList');
    if (!list) { return; }
    list.innerHTML = '';
    (items || []).forEach(function (item) {
      var li = document.createElement('li');
      li.textContent = item.text || '';
      li.addEventListener('click', function () {
        sendReaderAction('search-goto', String(item.index || 0));
      });
      list.appendChild(li);
    });
    if (!(items || []).length) {
      var li = document.createElement('li');
      li.textContent = '未找到匹配内容';
      list.appendChild(li);
    }
  }
  function requestBookmarks() { sendReaderAction('bookmarks-request'); }
  function requestNotes() { sendReaderAction('notes-request'); }
  function formatAnnotationTime(value) {
    if (!value) { return ''; }
    var n = Number(value);
    return isFinite(n) && n > 0 ? new Date(n).toLocaleString() : String(value);
  }
  function renderAnnotationList(list, items, type) {
    if (!list) { return; }
    list.innerHTML = '';
    (items || []).forEach(function (item, index) {
      var li = document.createElement('li');
      var title = document.createElement('div');
      title.className = 'app-annotation-title';
      title.textContent = type === 'bookmark'
        ? (item.name || ('书签 ' + (index + 1)))
        : (item.text || ('笔记 ' + (index + 1)));
      li.appendChild(title);
      if (type === 'note' && item.quote) {
        var quote = document.createElement('div');
        quote.className = 'app-annotation-quote';
        quote.textContent = '“' + item.quote + '”';
        li.appendChild(quote);
      }
      var meta = document.createElement('div');
      meta.className = 'app-annotation-meta';
      meta.textContent = formatAnnotationTime(item.time) + (item.position != null ? ' · 位置 ' + item.position : '');
      li.appendChild(meta);
      var del = document.createElement('button');
      del.type = 'button';
      del.className = 'app-annotation-delete';
      del.textContent = '×';
      del.title = '删除';
      del.addEventListener('click', function (e) {
        e.stopPropagation();
        sendReaderAction(type + '-delete', String(item.id != null ? item.id : index));
      });
      li.appendChild(del);
      li.addEventListener('click', function () {
        sendReaderAction(type + '-jump', String(item.position || 0));
      });
      list.appendChild(li);
    });
    if (!(items || []).length) {
      var empty = document.createElement('li');
      empty.textContent = type === 'bookmark' ? '暂无书签' : '暂无笔记';
      list.appendChild(empty);
    }
  }
  function renderBookmarks(items) { renderAnnotationList(document.getElementById('appBookmarkList'), items, 'bookmark'); }
  function renderNotes(items) { renderAnnotationList(document.getElementById('appNoteList'), items, 'note'); }
  function requestHighlights() { sendReaderAction('highlights-request'); }
  function renderHighlights(items) {
    var list = document.getElementById('appHighlightList');
    if (!list) { return; }
    list.innerHTML = '';
    (items || []).forEach(function (item, index) {
      var li = document.createElement('li');
      var text = document.createElement('div');
      text.className = 'app-annotation-title';
      text.textContent = item.text || ('高亮 ' + (index + 1));
      li.appendChild(text);
      var meta = document.createElement('div');
      meta.className = 'app-annotation-meta';
      meta.textContent = formatAnnotationTime(item.time) + (item.position != null ? ' · 位置 ' + item.position : '');
      li.appendChild(meta);
      var del = document.createElement('button');
      del.type = 'button';
      del.className = 'app-annotation-delete';
      del.textContent = '×';
      del.title = '删除';
      del.addEventListener('click', function (e) {
        e.stopPropagation();
        sendReaderAction('highlight-delete', String(item.id != null ? item.id : index));
      });
      li.appendChild(del);
      li.addEventListener('click', function () {
        sendReaderAction('highlight-jump', String(item.id != null ? item.id : index));
      });
      list.appendChild(li);
    });
    if (!(items || []).length) {
      var empty = document.createElement('li');
      empty.textContent = '暂无高亮';
      list.appendChild(empty);
    }
  }
  function requestVocab() { sendReaderAction('vocab-request'); }
  function renderVocab(items) {
    var list = document.getElementById('appVocabList');
    if (!list) { return; }
    list.innerHTML = '';
    (items || []).forEach(function (item, index) {
      var li = document.createElement('li');
      var title = document.createElement('div');
      title.className = 'app-annotation-title';
      title.textContent = item.word || '';
      li.appendChild(title);
      if (item.translation) {
        var trans = document.createElement('div');
        trans.className = 'app-annotation-quote';
        trans.textContent = item.translation;
        li.appendChild(trans);
      }
      var meta = document.createElement('div');
      meta.className = 'app-annotation-meta';
      meta.textContent = String(item.time || '') + (item.position != null ? ' · 位置 ' + item.position : '');
      li.appendChild(meta);
      var del = document.createElement('button');
      del.type = 'button';
      del.className = 'app-annotation-delete';
      del.textContent = '×';
      del.title = '删除';
      del.addEventListener('click', function (e) {
        e.stopPropagation();
        sendReaderAction('vocab-delete', String(index));
      });
      li.appendChild(del);
      li.addEventListener('click', function () {
        sendReaderAction('vocab-jump', String(item.position || 0));
      });
      list.appendChild(li);
    });
    if (!(items || []).length) {
      var empty = document.createElement('li');
      empty.textContent = '暂无生词';
      list.appendChild(empty);
    }
  }
  function requestSpeech() { sendReaderAction('speech-request'); }
  function renderSpeechState(state) {
    state = state || {};
    var select = document.getElementById('appSpeechVoice');
    if (select) {
      var current = String(state.voice != null ? state.voice : select.value || '');
      select.innerHTML = '';
      var def = document.createElement('option');
      def.value = '';
      def.textContent = '选择语音';
      select.appendChild(def);
      (state.voices || []).forEach(function (voice) {
        var option = document.createElement('option');
        option.value = String(voice.value);
        option.textContent = voice.label;
        select.appendChild(option);
      });
      select.value = current;
    }
    var status = document.getElementById('appSpeechStatus');
    if (status) { status.textContent = state.status || ''; }
    var playbackBtn = document.getElementById('appSpeechToggle');
    if (playbackBtn) { playbackBtn.textContent = state.speaking ? '停止朗读' : '开始朗读'; }
    var rate = document.getElementById('appSpeechRate');
    if (rate && state.rate) { rate.value = String(state.rate); }
    var pitch = document.getElementById('appSpeechPitch');
    if (pitch && state.pitch) { pitch.value = String(state.pitch); }
  }
  function requestProgress() { sendReaderAction('progress-request'); }
  function renderProgress(state) {
    state = state || {};
    var pct = Number(state.percent || 0);
    var fill = document.getElementById('appProgressFill');
    if (fill) { fill.style.width = Math.max(0, Math.min(100, pct)) + '%'; }
    var meta = document.getElementById('appProgressMeta');
    if (meta) {
      meta.textContent = '当前 ' + pct.toFixed(1) + '%' +
        (state.syncEnabled ? ' · 同步已开启' : ' · 同步已关闭') +
        (state.lastSync ? ' · 上次同步 ' + state.lastSync : '');
    }
    var jump = document.getElementById('appProgressJump');
    if (jump && document.activeElement !== jump) { jump.value = pct.toFixed(1); }
    var toggle = document.getElementById('appProgressSyncToggle');
    if (toggle) { toggle.textContent = state.syncEnabled ? '关闭同步' : '开启同步'; }
    var syncToggle = document.getElementById('appSyncEnabledToggle');
    if (syncToggle) {
      syncToggle.textContent = state.syncEnabled ? '禁用' : '启用';
      syncToggle.classList.toggle('active', !!state.syncEnabled);
    }
    var setText = function (id, v, fallback) {
      var el = document.getElementById(id);
      if (el) { el.textContent = v || fallback || '—'; }
    };
    setText('appSyncStatusText', state.backendStatus, '未连接');
    setText('appSyncServerAddress', state.serverAddress, '—');
    setText('appSyncConnectionMode', state.connectionMode, '—');
    setText('appSyncLastTime', state.lastSync, '从未同步');
    var interval = document.getElementById('appSyncInterval');
    if (interval && state.syncInterval && document.activeElement !== interval) {
      interval.value = String(state.syncInterval);
    }
  }
  function requestViewState() { sendReaderAction('view-request'); }
  function appFullscreenEl() {
    return document.fullscreenElement || document.webkitFullscreenElement || document.msFullscreenElement || null;
  }
  function renderViewState(state) {
    state = state || {};
    var fullscreen = !!appFullscreenEl() || !!state.fullscreen;
    var focus = !!state.focus;
    var wide = !!state.wide;
    var setLabel = function (id, label, active) {
      var el = document.getElementById(id);
      if (el) {
        el.textContent = label;
        el.classList.toggle('active', !!active);
      }
    };
    setLabel('appFocusToggle', focus ? '退出专注模式' : '进入专注模式', focus);
    setLabel('appFullWidthToggle', wide ? '退出宽屏阅读' : '开启宽屏阅读', wide);
    setLabel('appFullscreenToggle', fullscreen ? '退出全屏' : '进入全屏', fullscreen);
    var meta = document.getElementById('appViewModeMeta');
    if (meta) {
      meta.textContent = '专注：' + (focus ? '开' : '关') + ' · 宽屏：' + (wide ? '开' : '关') + ' · 全屏：' + (fullscreen ? '开' : '关');
    }
  }
  function toggleAppFullscreen() {
    try {
      if (appFullscreenEl()) {
        var exit = document.exitFullscreen || document.webkitExitFullscreen || document.msExitFullscreen;
        if (exit) { exit.call(document); }
      } else {
        var el = document.documentElement;
        var req = el.requestFullscreen || el.webkitRequestFullscreen || el.msRequestFullscreen;
        if (req) { req.call(el); }
      }
    } catch (e) {}
    setTimeout(function () { renderViewState({}); }, 120);
  }
  function requestJumpState() { sendReaderAction('jump-request'); }
  function renderJumpState(state) {
    state = state || {};
    var pct = Number(state.percent || 0);
    var input = document.getElementById('appJumpInput');
    if (input && document.activeElement !== input) { input.value = pct.toFixed(2); }
    var meta = document.getElementById('appJumpMeta');
    if (meta) { meta.textContent = '当前位置 ' + pct.toFixed(2) + '%'; }
    var toggle = document.getElementById('appMinimapToggle');
    if (toggle) {
      toggle.textContent = state.minimapVisible ? '隐藏缩略图' : '显示缩略图';
      toggle.classList.toggle('active', !!state.minimapVisible);
    }
  }
  var appToastTimer = null;
  function showAppToast(text) {
    var toast = document.getElementById('appToast');
    if (!toast) {
      toast = document.createElement('div');
      toast.id = 'appToast';
      document.getElementById('appReaderView').appendChild(toast);
    }
    toast.textContent = text;
    toast.hidden = false;
    clearTimeout(appToastTimer);
    appToastTimer = setTimeout(function () { toast.hidden = true; }, 3000);
  }
  function requestThemeState() { sendReaderAction('theme-request'); }
  var appThemeColors = {};
  var appThemeOriginal = '';
  var appThemePreviewValue = '';
  var appThemeOpen = false;
  function appThemeLabel(value) {
    var sel = document.getElementById('appThemeSelect');
    if (sel) {
      for (var i = 0; i < sel.options.length; i++) {
        if (sel.options[i].value === value) { return sel.options[i].textContent || value; }
      }
    }
    return value || '';
  }
  function syncAppThemeTrigger(value) {
    var trigger = document.getElementById('appThemeTrigger');
    if (trigger) { trigger.textContent = appThemeLabel(value); }
    var list = document.getElementById('appThemeList');
    if (list) {
      Array.prototype.forEach.call(list.querySelectorAll('.br-theme-option'), function (btn) {
        btn.classList.toggle('active', btn.getAttribute('data-value') === value);
      });
    }
  }
  function closeAppThemePicker(restore) {
    if (!appThemeOpen) { return; }
    appThemeOpen = false;
    var picker = document.getElementById('appThemePicker');
    var list = document.getElementById('appThemeList');
    var trigger = document.getElementById('appThemeTrigger');
    if (list) { list.hidden = true; }
    if (trigger) { trigger.setAttribute('aria-expanded', 'false'); }
    if (picker) { picker.classList.remove('open'); }
    if (restore && appThemeOriginal) {
      appThemePreviewValue = appThemeOriginal;
      sendReaderAction('theme', appThemeOriginal, { preview: true });
      var sel = document.getElementById('appThemeSelect');
      if (sel) { sel.value = appThemeOriginal; }
      syncAppThemeTrigger(appThemeOriginal);
    }
  }
  function previewAppTheme(value) {
    if (value === appThemePreviewValue) { return; }
    appThemePreviewValue = value;
    sendReaderAction('theme', value, { preview: true });
    syncAppThemeTrigger(value);
  }
  function commitAppTheme(value) {
    var sel = document.getElementById('appThemeSelect');
    if (sel) { sel.value = value; }
    appThemePreviewValue = value;
    sendReaderAction('theme', value);
    closeAppThemePicker(false);
    syncAppThemeTrigger(value);
    appThemeOriginal = value;
  }
  function openAppThemePicker() {
    var picker = document.getElementById('appThemePicker');
    var list = document.getElementById('appThemeList');
    var trigger = document.getElementById('appThemeTrigger');
    var sel = document.getElementById('appThemeSelect');
    if (!picker || !list || !trigger || !sel || appThemeOpen) { return; }
    appThemeOriginal = sel.value;
    appThemePreviewValue = sel.value;
    appThemeOpen = true;
    list.hidden = false;
    picker.classList.add('open');
    trigger.setAttribute('aria-expanded', 'true');
    var active = list.querySelector('.br-theme-option.active') || list.querySelector('.br-theme-option');
    if (active) { active.focus(); }
  }
  function renderThemeState(state) {
    state = state || {};
    var select = document.getElementById('appThemeSelect');
    if (!select) { return; }
    var current = String(state.value != null ? state.value : select.value || '');
    select.innerHTML = '';
    var list = document.getElementById('appThemeList');
    if (list) { list.innerHTML = ''; }
    appThemeColors = state.colors || {};
    (state.options || []).forEach(function (item) {
      var option = document.createElement('option');
      option.value = String(item.value);
      option.textContent = item.label;
      select.appendChild(option);
      if (list) {
        var btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'br-theme-option';
        btn.setAttribute('role', 'option');
        btn.setAttribute('data-value', option.value);
        var color = appThemeColors[option.value];
        if (color) {
          var sw = document.createElement('span');
          sw.className = 'br-theme-swatch';
          sw.setAttribute('aria-hidden', 'true');
          sw.style.background = color.background || '#fff';
          sw.style.color = color.text || '#222';
          sw.style.fontSize = '10px';
          sw.style.lineHeight = '16px';
          sw.style.textAlign = 'center';
          sw.textContent = 'A';
          btn.appendChild(sw);
        }
        var label = document.createElement('span');
        label.textContent = item.label;
        btn.appendChild(label);
        list.appendChild(btn);
      }
    });
    if (current) { select.value = current; }
    syncAppThemeTrigger(current);
  }
  function requestEncryptedState() { sendReaderAction('encrypted-request'); }
  function renderEncryptedState(state) {
    state = state || {};
    var btn = document.getElementById('appUnlockBtn');
    if (btn) { btn.hidden = !state.encrypted; }
    var meta = document.getElementById('appUnlockMeta');
    if (meta) { meta.textContent = state.message || (state.encrypted ? '本书已加密，请输入密码' : '本书未加密或已解锁'); }
  }
  var APP_PANEL_IDS = ['appReaderSettings', 'appSearchPanel', 'appTocPanel',
    'appBookmarkPanel', 'appNotePanel', 'appHighlightPanel', 'appVocabPanel',
    'appSpeechPanel', 'appProgressPanel', 'appViewModePanel', 'appJumpPanel', 'appUnlockPanel'];
  var syncIntervalEl = document.getElementById('appSyncInterval');
  if (syncIntervalEl) {
    syncIntervalEl.addEventListener('change', function () {
      sendReaderAction('progress-sync-interval', syncIntervalEl.value);
    });
  }
  function hideAllAppPanels() {
    APP_PANEL_IDS.forEach(function (id) {
      var panel = document.getElementById(id);
      if (panel) { panel.hidden = true; panel.setAttribute('aria-hidden', 'true'); }
    });
    var backdrop = document.getElementById('appPanelBackdrop');
    if (backdrop) { backdrop.hidden = true; }
  }
  function openAppPanel(id) {
    APP_PANEL_IDS.forEach(function (pid) {
      var panel = document.getElementById(pid);
      if (!panel) { return; }
      panel.hidden = pid !== id;
      panel.setAttribute('aria-hidden', pid === id ? 'false' : 'true');
    });
    var active = document.getElementById(id);
    var backdrop = document.getElementById('appPanelBackdrop');
    if (backdrop) { backdrop.hidden = false; }
    if (active) {
      active.setAttribute('role', 'dialog');
      active.setAttribute('aria-modal', 'true');
      setTimeout(function () {
        var focusable = active.querySelector('input:not([type="hidden"]), select, textarea, button');
        if (focusable) { try { focusable.focus(); } catch (e) {} }
      }, 0);
    }
  }
  function sendReaderAction(action, value, extra) {
    var frame = document.getElementById('appReaderFrame');
    if (frame && frame.contentWindow) {
      var msg = { source: 'br-app-shell', action: action, value: value || '' };
      if (extra) { Object.keys(extra).forEach(function (k) { msg[k] = extra[k]; }); }
      frame.contentWindow.postMessage(msg, '*');
    }
  }
  window.addEventListener('DOMContentLoaded', function () {
    var back = document.getElementById('appReaderBackBtn');
    if (back) { back.addEventListener('click', function () { showLibrary(true); }); }
    var toolbarToggle = document.getElementById('appToolbarToggle');
    if (toolbarToggle) {
      toolbarToggle.addEventListener('click', function (e) {
        e.stopPropagation();
        if (toolbarCollapseTimer) { clearTimeout(toolbarCollapseTimer); toolbarCollapseTimer = null; }
        setToolbarCollapsed(false);
      });
    }
    document.addEventListener('click', function (e) {
      if (current !== 'reader') { return; }
      if (document.documentElement.classList.contains('br-toolbar-collapsed')) { return; }
      var t = e.target;
      if (t && t.closest && (t.closest('#appToolbarToggle') ||
          t.closest('#appReaderToolbar') || t.closest('.br-app-settings'))) { return; }
      setToolbarCollapsed(true);
    });
    var backdrop = document.getElementById('appPanelBackdrop');
    if (backdrop) { backdrop.addEventListener('click', hideAllAppPanels); }
    ['fullscreenchange', 'webkitfullscreenchange', 'MSFullscreenChange'].forEach(function (evt) {
      document.addEventListener(evt, function () { renderViewState({}); });
    });
    document.addEventListener('click', function (e) {
      var readerView = document.getElementById('appReaderView');
      if (!readerView || !readerView.classList.contains('active')) { return; }
      if (!e.target || !e.target.closest) { return; }
      var btn = e.target.closest('button');
      if (!btn) { return; }
        var shellAction = btn.getAttribute('data-shell-action');
        if (shellAction && shellAction.indexOf('close') === 0) { hideAllAppPanels(); return; }
        if (shellAction === 'library') { showLibrary(true); return; }
        if (shellAction === 'settings') { openAppPanel('appReaderSettings'); requestThemeState(); return; }
        if (shellAction === 'editor') {
          hideAllAppPanels();
          showAppToast('正在打开编辑器…');
          sendReaderAction('editor');
          return;
        }
        if (shellAction === 'syncProgress') {
          /* 工具栏的「同步」= 旧版 manualSync()，把当前滚动进度 POST 到后端。 */
          showAppToast('正在同步阅读进度…');
          sendReaderAction('progress-sync-now');
          return;
        }
        if (shellAction === 'unlockPanel') {
          openAppPanel('appUnlockPanel');
          requestEncryptedState();
          return;
        }
        if (shellAction === 'unlockBook') {
          var unlockInput = document.getElementById('appUnlockInput');
          var pwd = unlockInput ? unlockInput.value : '';
          if (!pwd) { window.alert('请输入密码'); return; }
          sendReaderAction('unlock-book', pwd);
          return;
        }
        if (shellAction === 'toc') {
          openAppPanel('appTocPanel');
          requestToc();
          return;
        }
        if (shellAction === 'chapterSearch') {
          openAppPanel('appTocPanel');
          requestToc();
          var tocQ = document.getElementById('appTocSearch');
          if (tocQ) { tocQ.focus(); tocQ.select(); }
          return;
        }
        if (shellAction === 'search') {
          openAppPanel('appSearchPanel');
          var appSearchInput = document.getElementById('appSearchInput');
          if (appSearchInput) { appSearchInput.focus(); }
          return;
        }
        if (shellAction === 'bookmarks') {
          openAppPanel('appBookmarkPanel');
          requestBookmarks();
          return;
        }
        if (shellAction === 'bookmarkAdd') {
          var bookmarkName = window.prompt('书签名称（可留空）:', '');
          if (bookmarkName !== null) { sendReaderAction('bookmark-add', bookmarkName); }
          return;
        }
        if (shellAction === 'notes') {
          openAppPanel('appNotePanel');
          requestNotes();
          return;
        }
        if (shellAction === 'noteAdd') {
          var appNoteInput = document.getElementById('appNoteInput');
          var noteText = appNoteInput ? appNoteInput.value.trim() : '';
          if (!noteText) { window.alert('请输入笔记内容'); return; }
          sendReaderAction('note-add', noteText);
          appNoteInput.value = '';
          return;
        }
        if (shellAction === 'highlights') {
          openAppPanel('appHighlightPanel');
          requestHighlights();
          return;
        }
        if (shellAction === 'highlightAdd') { sendReaderAction('highlight-add'); return; }
        if (shellAction === 'vocab') {
          openAppPanel('appVocabPanel');
          requestVocab();
          return;
        }
        if (shellAction === 'vocabAdd') {
          var vocabWord = document.getElementById('appVocabWord');
          var vocabTrans = document.getElementById('appVocabTranslation');
          var word = vocabWord ? vocabWord.value.trim() : '';
          if (!word) { window.alert('请输入生词'); return; }
          sendReaderAction('vocab-add', JSON.stringify({ word: word, translation: vocabTrans ? vocabTrans.value.trim() : '' }));
          vocabWord.value = '';
          if (vocabTrans) { vocabTrans.value = ''; }
          return;
        }
        if (shellAction === 'vocabSync') { requestVocab(); return; }
        if (shellAction === 'speech') {
          openAppPanel('appSpeechPanel');
          requestSpeech();
          return;
        }
        if (shellAction === 'speechToggle') { sendReaderAction('speech-toggle'); return; }
        if (shellAction === 'speechStop') { sendReaderAction('speech-stop'); return; }
        if (shellAction === 'progress') {
          openAppPanel('appProgressPanel');
          requestProgress();
          return;
        }
        if (shellAction === 'progressSave') { sendReaderAction('progress-save'); return; }
        if (shellAction === 'progressReload') { sendReaderAction('progress-reload'); return; }
        if (shellAction === 'progressSyncToggle') { sendReaderAction('progress-sync-toggle'); return; }
        if (shellAction === 'progressSyncSettings') {
          var syncBox = document.getElementById('appProgressSyncSettings');
          if (syncBox) { syncBox.hidden = !syncBox.hidden; }
          if (syncBox && !syncBox.hidden) { sendReaderAction('progress-sync-settings'); }
          return;
        }
        if (shellAction === 'progressSyncSettingsClose') {
          var syncBox2 = document.getElementById('appProgressSyncSettings');
          if (syncBox2) { syncBox2.hidden = true; }
          return;
        }
        if (shellAction === 'progressJump') {
          var progressJump = document.getElementById('appProgressJump');
          var pct = progressJump ? parseFloat(progressJump.value) : 0;
          if (!isFinite(pct)) { window.alert('请输入有效百分比'); return; }
          sendReaderAction('progress-jump', String(pct));
          return;
        }
        if (shellAction === 'viewMode') {
          openAppPanel('appViewModePanel');
          requestViewState();
          return;
        }
        if (shellAction === 'focusToggle') {
          sendReaderAction('focus');
          setTimeout(requestViewState, 120);
          return;
        }
        if (shellAction === 'fullWidthToggle') {
          sendReaderAction('fullWidth');
          setTimeout(requestViewState, 120);
          return;
        }
        if (shellAction === 'fullscreenToggle') { toggleAppFullscreen(); return; }
        if (shellAction === 'jumpPanel') {
          openAppPanel('appJumpPanel');
          requestJumpState();
          return;
        }
        if (shellAction === 'jumpTo') {
          var jumpInput = document.getElementById('appJumpInput');
          var pct2 = jumpInput ? parseFloat(jumpInput.value) : 0;
          if (!isFinite(pct2)) { window.alert('请输入有效百分比'); return; }
          sendReaderAction('jump-to', String(Math.max(0, Math.min(100, pct2))));
          setTimeout(requestJumpState, 350);
          return;
        }
        if (shellAction === 'jumpQuick') {
          sendReaderAction('jump-to', btn.getAttribute('data-value') || '0');
          setTimeout(requestJumpState, 350);
          return;
        }
        if (shellAction === 'minimapToggle') {
          sendReaderAction('minimap-toggle');
          setTimeout(requestJumpState, 150);
          return;
        }
        var action = btn.getAttribute('data-reader-action');
        if (action) { sendReaderAction(action, btn.getAttribute('data-value') || ''); }
    });
    var frame = document.getElementById('appReaderFrame');
    if (frame) {
      frame.addEventListener('load', function () {
        setTimeout(function () {
          requestToc();
          requestBookmarks();
          requestNotes();
          requestHighlights();
          requestVocab();
          requestSpeech();
          requestProgress();
          requestViewState();
          requestJumpState();
          requestThemeState();
          requestEncryptedState();
        }, 600);
      });
    }
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') {
        hideAllAppPanels();
        // 焦点可能只在外壳的 iframe 元素上，阅读器收不到 ESC；转发过去关闭弹窗
        sendReaderAction('escape');
        return;
      }
      // 阅读视图下，焦点可能只在外壳的 iframe 元素或工具栏按钮上（尚未进入 iframe 文档），
      // 此时阅读器自身的 keydown 收不到按键。裸按 L / 老板键(/) 转发给阅读器。
      var readerView = document.getElementById('appReaderView');
      if (!readerView || !readerView.classList.contains('active')) { return; }
      if (e.repeat || e.metaKey || e.ctrlKey || e.altKey) { return; }
      var isL = e.key === 'l' || e.key === 'L' || e.code === 'KeyL';
      var isBoss = e.key === '/' || e.code === 'Slash';
      if (!isL && !isBoss) { return; }
      var t = e.target;
      if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT' || t.isContentEditable)) { return; }
      e.preventDefault();
      sendReaderAction(isBoss ? 'boss-toggle' : 'lock');
    });
    var tocSearch = document.getElementById('appTocSearch');
    if (tocSearch) {
      tocSearch.addEventListener('input', function () {
        if (typeof applyTocFilter === 'function') { applyTocFilter(); }
      });
    }
    var appSearchInput = document.getElementById('appSearchInput');
    if (appSearchInput) {
      var searchTimer = null;
      appSearchInput.addEventListener('input', function () {
        clearTimeout(searchTimer);
        searchTimer = setTimeout(function () {
          sendReaderAction('search-run', appSearchInput.value);
        }, 250);
      });
    }
    var appSpeechVoice = document.getElementById('appSpeechVoice');
    if (appSpeechVoice) {
      appSpeechVoice.addEventListener('change', function () {
        sendReaderAction('speech-voice', appSpeechVoice.value);
      });
    }
    var appSpeechRate = document.getElementById('appSpeechRate');
    if (appSpeechRate) {
      appSpeechRate.addEventListener('input', function () {
        sendReaderAction('speech-rate', appSpeechRate.value);
      });
    }
    var appSpeechPitch = document.getElementById('appSpeechPitch');
    if (appSpeechPitch) {
      appSpeechPitch.addEventListener('input', function () {
        sendReaderAction('speech-pitch', appSpeechPitch.value);
      });
    }
    var appThemeSelect = document.getElementById('appThemeSelect');
    if (appThemeSelect) {
      appThemeSelect.addEventListener('change', function () {
        commitAppTheme(appThemeSelect.value);
      });
    }
    var themeTrigger = document.getElementById('appThemeTrigger');
    var themeList = document.getElementById('appThemeList');
    var themePicker = document.getElementById('appThemePicker');
    if (themeTrigger && themeList && themePicker) {
      themeTrigger.addEventListener('click', function () {
        if (appThemeOpen) { closeAppThemePicker(true); themeTrigger.focus(); }
        else { openAppThemePicker(); }
      });
      themeTrigger.addEventListener('keydown', function (e) {
        if (e.key === 'ArrowDown' || e.key === 'ArrowUp' || e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          openAppThemePicker();
        }
      });
      /* 鼠标移到或键盘焦点落在哪个主题上，立即在 iframe 中预览该主题 */
      themeList.addEventListener('mouseover', function (e) {
        var btn = e.target.closest && e.target.closest('.br-theme-option');
        if (btn) { previewAppTheme(btn.getAttribute('data-value')); }
      });
      themeList.addEventListener('focusin', function (e) {
        var btn = e.target.closest && e.target.closest('.br-theme-option');
        if (btn) { previewAppTheme(btn.getAttribute('data-value')); }
      });
      themeList.addEventListener('click', function (e) {
        var btn = e.target.closest && e.target.closest('.br-theme-option');
        if (btn) { commitAppTheme(btn.getAttribute('data-value')); }
      });
      themeList.addEventListener('keydown', function (e) {
        var btns = Array.prototype.slice.call(themeList.querySelectorAll('.br-theme-option'));
        var idx = btns.indexOf(document.activeElement);
        if (e.key === 'ArrowDown') {
          e.preventDefault();
          if (btns.length) { btns[Math.min(btns.length - 1, idx + 1)].focus(); }
        } else if (e.key === 'ArrowUp') {
          e.preventDefault();
          if (btns.length) { btns[Math.max(0, idx - 1)].focus(); }
        } else if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          if (btns[idx]) { commitAppTheme(btns[idx].getAttribute('data-value')); }
        } else if (e.key === 'Escape') {
          e.preventDefault();
          closeAppThemePicker(true);
          themeTrigger.focus();
        }
      });
      document.addEventListener('click', function (e) {
        if (appThemeOpen && !themePicker.contains(e.target)) { closeAppThemePicker(true); }
      });
    }
  });
  var brOriginalAppTitle = document.title;
  function setAppBossMode(active) {
    try {
      if (active) { brOriginalAppTitle = document.title; }
      document.documentElement.classList.toggle('br-boss-mode', !!active);
      document.title = active ? '百度一下,你就知道' : brOriginalAppTitle;
      if (active) { hideAllAppPanels(); }
    } catch (e) {}
  }
  window.addEventListener('message', function (ev) {
    var d = ev && ev.data;
    if (!d || d.source !== 'br-reader') { return; }
    if (d.type === 'boss-mode') { setAppBossMode(!!d.active); }
    // 点击 iframe 内的阅读内容不会冒泡到父文档，由阅读器通知外壳收起菜单
    if (d.type === 'reader-click') { setToolbarCollapsed(true); }
    if (d.type === 'toc') { renderToc(d.items || []); }
    if (d.type === 'search-results') { renderSearchResults(d.items || []); }
    if (d.type === 'bookmarks') { renderBookmarks(d.items || []); }
    if (d.type === 'notes') { renderNotes(d.items || []); }
    if (d.type === 'highlights') { renderHighlights(d.items || []); }
    if (d.type === 'vocab') { renderVocab(d.items || []); }
    if (d.type === 'speech-state') { renderSpeechState(d.state || {}); }
    if (d.type === 'progress-state') { renderProgress(d.state || {}); }
    if (d.type === 'view-state') { renderViewState(d.state || {}); }
    if (d.type === 'jump-state') { renderJumpState(d.state || {}); }
    if (d.type === 'theme-state') { renderThemeState(d.state || {}); }
    if (d.type === 'legacy-toolbar') {
      document.documentElement.classList.toggle('br-legacy-toolbar-on', !!d.active);
      setToolbarCollapsed(false);
    }
    /* 阅读器内按 Shift+T：切换统一外壳的新版顶部工具栏（而非旧版 iframe 工具栏） */
    if (d.type === 'toggle-app-toolbar') {
      if (current !== 'reader') { return; }
      if (toolbarCollapseTimer) { clearTimeout(toolbarCollapseTimer); toolbarCollapseTimer = null; }
      if (document.documentElement.classList.contains('br-legacy-toolbar-on')) {
        sendReaderAction('legacyToolbar', '', { active: false });
      } else {
        if (document.documentElement.classList.contains('br-toolbar-collapsed')) {
          setToolbarCollapsed(false);
        } else {
          hideAllAppPanels();
          setToolbarCollapsed(true);
        }
      }
    }
    if (d.type === 'editor-state') {
      showAppToast(d.message || (d.available ? '编辑器已打开' : '编辑器入口不可用，请重新打开本书'));
    }
    if (d.type === 'encrypted-state') { renderEncryptedState(d.state || {}); }
    /* 阅读器 iframe 的全屏设置页自带返回箭头：同步隐藏外壳菜单圆点与顶栏，
       否则会压在返回箭头与设置内容之上；关闭设置页后恢复。 */
    if (d.type === 'settings-view') {
      document.documentElement.classList.toggle('br-settings-open', !!d.active);
    }
    if (d.type === 'go-library') {
      document.documentElement.classList.remove('br-settings-open');
      showLibrary(true);
    }
  });
  window.BRAppReaderToolbar = {
    send: sendReaderAction,
    requestToc: requestToc,
    renderToc: renderToc,
    requestBookmarks: requestBookmarks,
    renderBookmarks: renderBookmarks,
    requestNotes: requestNotes,
    renderNotes: renderNotes,
    requestHighlights: requestHighlights,
    renderHighlights: renderHighlights,
    requestVocab: requestVocab,
    renderVocab: renderVocab,
    requestSpeech: requestSpeech,
    renderSpeechState: renderSpeechState,
    requestProgress: requestProgress,
    renderProgress: renderProgress,
    requestViewState: requestViewState,
    renderViewState: renderViewState,
    toggleAppFullscreen: toggleAppFullscreen,
    requestJumpState: requestJumpState,
    renderJumpState: renderJumpState,
    requestThemeState: requestThemeState,
    renderThemeState: renderThemeState,
    requestEncryptedState: requestEncryptedState,
    renderEncryptedState: renderEncryptedState
  };
  window.BRAppRouter = {
    showLibrary: showLibrary,
    showReader: showReader,
    start: start,
    current: function () { return current; }
  };
})();
"""

# 标签页伪装：切到其他标签时把标题改成 innocuous 的“百度一下”，切回来还原。
# 与旧阅读页 browser_reader.py 的 title_change_script 行为一致；统一壳（书库页 /
# 阅读视图）本身也需要，否则从书库标签切走时标题仍暴露“书库”。
TITLE_GUARD_JS = r"""
(function () {
  'use strict';
  var HIDDEN_TITLE = '百度一下，你就知道';
  /* 真实标题放在全局，APP_ROUTER_JS 进入阅读视图时更新为书名；
     切走标签只改 document.title，切回来恢复当前视图的名字而不是初始的“书库”。 */
  window.__BR_REAL_TITLE__ = document.title || '';
  function apply() {
    try {
      if (document.hidden) { document.title = HIDDEN_TITLE; }
      else { document.title = window.__BR_REAL_TITLE__ || document.title; }
    } catch (e) {}
  }
  window.__BR_SET_REAL_TITLE__ = function (t) {
    window.__BR_REAL_TITLE__ = String(t || '');
    apply();
  };
  /* 只用 visibilitychange + document.hidden 判断“切换标签/最小化”。
     不要用 blur 兜底：点击页面内的 iframe 阅读区时顶层 window 也会 blur，
     会把仍可见页面的标题误改成“百度一下”。 */
  document.addEventListener('visibilitychange', apply);
  apply();
})();
"""

_PORTAL_TEMPLATE = r"""<!DOCTYPE html>
<html lang="__LANG__">
<head>
<meta charset="UTF-8">
__STARTUP_GATE_EARLY__
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<meta name="theme-color" content="#2f7cf6">
<meta name="apple-mobile-web-app-capable" content="yes">
<title>__PORTAL_TITLE__</title>
<link rel="manifest" href="/manifest.webmanifest">
<style>
:root{--br-page-bg:#f5f6f8;--br-page-fg:#222;--br-card-bg:#fff;--br-nav-border:#e3e5e9}
*{box-sizing:border-box}
body{margin:0;background:var(--br-page-bg);color:var(--br-page-fg);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;-webkit-font-smoothing:antialiased}
button,input,select{font-family:inherit}
__RESPONSIVE_CSS__
__PORTAL_CSS__
__PORTAL_MGMT_CSS__
__STARTUP_GATE_CSS__
__SCROLL_NAV_CSS__
__APP_SHELL_CSS__
</style>
</head>
<body>
<div id="brLoadingMask" role="status" aria-live="polite">
  <div class="br-loading-card">
    <div class="br-loading-spinner" aria-hidden="true"></div>
    <div class="br-loading-text" id="brLoadingText">__PORTAL_LOADING__…</div>
  </div>
</div>
<div id="appLibraryView" class="app-view active">
<div class="br-portal" id="portalRoot">
  <header class="br-portal-hero">
    <div class="br-portal-hero-main">
      <div class="br-portal-brand">
        <span class="br-portal-logo" aria-hidden="true">N</span>
        <div class="br-portal-brand-text">
          <h1>__PORTAL_TITLE__</h1>
          <p>__PORTAL_TAGLINE__</p>
        </div>
      </div>
      <div class="br-portal-hero-actions" id="brPortalHeroActions">
        <span class="br-net-badge offline" id="netBadge">__OFFLINE__</span>
        <button type="button" id="refreshBtn" class="br-portal-icon-btn" title="__PORTAL_REFRESH__" aria-label="__PORTAL_REFRESH__">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 11a8 8 0 1 0-2.3 5.6"/><path d="M20 4v7h-7"/></svg>
          <span>__PORTAL_REFRESH__</span>
        </button>
        <button type="button" id="uploadBtn" class="br-portal-icon-btn" title="__PORTAL_UPLOAD__" aria-label="__PORTAL_UPLOAD__">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 16V4M6 10l6-6 6 6"/><path d="M4 18v2h16v-2"/></svg>
          <span>__PORTAL_UPLOAD__</span>
        </button>
        <input type="file" id="uploadInput" accept=".txt,.md,.html,.htm,.epub,.pdf,.mobi,.azw,.azw3" multiple hidden>
        <button type="button" id="exportNotesBtn" class="br-portal-icon-btn" title="__PORTAL_EXPORT_NOTES__" aria-label="__PORTAL_EXPORT_NOTES__">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3v12M7 10l5 5 5-5"/><path d="M4 19h16"/></svg>
          <span>__PORTAL_EXPORT_NOTES__</span>
        </button>
        <button type="button" id="exportNotesMdBtn" class="br-portal-icon-btn" title="__PORTAL_EXPORT_NOTES_MD__" aria-label="__PORTAL_EXPORT_NOTES_MD__">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 3h9l4 4v14H6z"/><path d="M9 12h7M9 16h5"/></svg>
          <span>__PORTAL_EXPORT_NOTES_MD__</span>
        </button>
        <button type="button" id="importNotesBtn" class="br-portal-icon-btn" title="__PORTAL_IMPORT_NOTES__" aria-label="__PORTAL_IMPORT_NOTES__">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 16V4M6 10l6-6 6 6"/><path d="M4 19h16"/></svg>
          <span>__PORTAL_IMPORT_NOTES__</span>
        </button>
        <input type="file" id="importNotesInput" accept=".json,application/json" hidden>
        <button type="button" id="backupExportBtn" class="br-portal-icon-btn" title="__PORTAL_BACKUP_EXPORT__" aria-label="__PORTAL_BACKUP_EXPORT__">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v6c0 1.7 3.6 3 8 3s8-1.3 8-3V5"/><path d="M12 14v6M9 17l3 3 3-3"/></svg>
          <span>__PORTAL_BACKUP_EXPORT__</span>
        </button>
        <button type="button" id="backupImportBtn" class="br-portal-icon-btn" title="__PORTAL_BACKUP_IMPORT__" aria-label="__PORTAL_BACKUP_IMPORT__">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v6c0 1.7 3.6 3 8 3s8-1.3 8-3V5"/><path d="M12 20v-6M9 17l3-3 3 3"/></svg>
          <span>__PORTAL_BACKUP_IMPORT__</span>
        </button>
        <input type="file" id="backupImportInput" accept=".json,application/json" hidden>
        <button type="button" id="undoDeleteBtn" class="br-portal-icon-btn" title="__PORTAL_UNDO_DELETE__" aria-label="__PORTAL_UNDO_DELETE__">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 14L4 9l5-5"/><path d="M4 9h10a6 6 0 0 1 0 12h-3"/></svg>
          <span>__PORTAL_UNDO_DELETE__</span>
        </button>
        <button type="button" id="libraryStatsBtn" class="br-portal-icon-btn" title="__PORTAL_STATS__" aria-label="__PORTAL_STATS__">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 20V10M10 20V4M16 20v-7M2 20h20"/></svg>
          <span>__PORTAL_STATS__</span>
        </button>
        <button type="button" id="portalFilterBtn" class="br-portal-icon-btn" title="__PORTAL_FILTER__" aria-label="__PORTAL_FILTER__">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 6h16M7 12h10M10 18h4"/></svg>
          <span>__PORTAL_FILTER__</span>
        </button>
        <button type="button" id="portalSettingsBtn" class="br-portal-icon-btn br-portal-settings-btn" title="__PORTAL_SETTINGS__" aria-label="__PORTAL_SETTINGS__">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2"/><circle cx="9" cy="17" r="2"/></svg>
          <span>__PORTAL_SETTINGS__</span>
        </button>
      </div>
    </div>
    <div class="br-portal-hero-foot">
      <span class="br-portal-count" id="bookCount">__PORTAL_COUNT__</span>
      <span class="br-portal-divider" aria-hidden="true"></span>
      <span id="tip"></span>
    </div>
  </header>

  <div class="br-portal-controls">
    <div class="br-organize-bar" id="organizeBar">
      <select id="portalSort" aria-label="__PORTAL_SORT__"></select>
      <select id="portalGroup" aria-label="__PORTAL_GROUP__"></select>
      <select id="portalSmartList" aria-label="__PORTAL_SMART_SELECT__"></select>
      <button type="button" id="portalSmartSave" title="__PORTAL_SMART_SAVE__" aria-label="__PORTAL_SMART_SAVE__">__PORTAL_SMART_SAVE__</button>
      <button type="button" id="portalSmartApply" title="__PORTAL_SMART_APPLY__" aria-label="__PORTAL_SMART_APPLY__">__PORTAL_SMART_APPLY__</button>
      <button type="button" id="portalSmartDelete" title="__PORTAL_SMART_DELETE__" aria-label="__PORTAL_SMART_DELETE__">__PORTAL_SMART_DELETE__</button>
    </div>
    <div class="br-search-wrap">
      <svg class="br-search-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="M20 20l-3.6-3.6"/></svg>
      <input type="search" id="searchInput" placeholder="__PORTAL_SEARCH__">
    </div>
    <div class="br-author-filter" id="authorFilterBar" style="display:none">
      <span>__PORTAL_AUTHOR_FILTER__：<strong id="authorFilterName"></strong></span>
      <button type="button" id="authorFilterClear">__PORTAL_AUTHOR_CLEAR__</button>
    </div>
    <div class="br-portal-tabs" role="tablist">
      <button type="button" id="tabHistory" class="br-portal-tab" role="tab">__PORTAL_HISTORY__</button>
      <button type="button" id="tabLocal" class="br-portal-tab" role="tab">__PORTAL_LOCAL_BOOKS__</button>
      <button type="button" id="tabNetwork" class="br-portal-tab active" role="tab">__PORTAL_NETWORK_BOOKS__</button>
      <button type="button" id="manageLocalBtn" class="br-portal-tab br-manage-local-btn" role="button" title="__PORTAL_MANAGE_LOCAL__">__PORTAL_MANAGE_LOCAL__</button>
    </div>
    <div class="br-local-manage-bar" id="localManageBar" style="display:none">
      <label class="br-local-select-all"><input type="checkbox" id="localSelectAll"> __PORTAL_SELECT_ALL__</label>
      <button type="button" id="localDeleteSelected" class="br-local-danger">__PORTAL_DELETE_SELECTED__</button>
      <button type="button" id="localDeleteAll" class="br-local-danger">__PORTAL_DELETE_ALL__</button>
      <button type="button" id="localManageExit">__PORTAL_CANCEL__</button>
    </div>
  </div>

  <section class="br-recent-section" id="recentSection" style="display:none">
    <div class="br-recent-head">
      <h2>__PORTAL_RECENT_TITLE__</h2>
      <button type="button" id="recentViewAll">__PORTAL_RECENT_VIEW_ALL__</button>
    </div>
    <div class="br-recent-strip" id="recentStrip"></div>
  </section>

  <nav class="br-portal-pager br-portal-pager-top" id="pagerTop" aria-label="__PORTAL_PAGE_LABEL__" style="display:none">
    <button type="button" id="prevPageTop" class="br-pager-btn" aria-label="__PORTAL_PREV__" title="__PORTAL_PREV__">&#8249;</button>
    <div class="br-pager-numbers" id="pageNumbersTop"></div>
    <button type="button" id="nextPageTop" class="br-pager-btn" aria-label="__PORTAL_NEXT__" title="__PORTAL_NEXT__">&#8250;</button>
    <span class="br-pager-info" id="pageInfoTop"></span>
    <span class="br-pager-jump"><span>__PORTAL_JUMP__</span>
      <input type="number" id="jumpPageTop" class="br-pager-jump-input" min="1" max="1" step="1" placeholder="1" aria-label="__PORTAL_JUMP__">
      <button type="button" id="jumpGoTop" class="br-pager-jump-btn">__PORTAL_JUMP_GO__</button>
    </span>
  </nav>
  <div class="book-grid" id="bookGrid"></div>
  <div class="br-portal-empty" id="empty" style="display:none"></div>
__PORTAL_MGMT_HTML__
  <nav class="br-portal-pager" id="pager" aria-label="__PORTAL_PAGE_LABEL__" style="display:none">
    <button type="button" id="prevPage" class="br-pager-btn" aria-label="__PORTAL_PREV__" title="__PORTAL_PREV__">&#8249;</button>
    <div class="br-pager-numbers" id="pageNumbers"></div>
    <button type="button" id="nextPage" class="br-pager-btn" aria-label="__PORTAL_NEXT__" title="__PORTAL_NEXT__">&#8250;</button>
    <span class="br-pager-info" id="pageInfo"></span>
    <span class="br-pager-jump"><span>__PORTAL_JUMP__</span>
      <input type="number" id="jumpPage" class="br-pager-jump-input" min="1" max="1" step="1" placeholder="1" aria-label="__PORTAL_JUMP__">
      <button type="button" id="jumpGo" class="br-pager-jump-btn">__PORTAL_JUMP_GO__</button>
    </span>
  </nav>
</div>

<nav class="br-mobile-nav br-portal-nav" id="brMobileNav">
  <button type="button" data-nav="library" class="active"><span class="br-nav-icon">&#128218;</span><span>__LIBRARY__</span></button>
  <button type="button" data-nav="offline"><span class="br-nav-icon">&#128190;</span><span>__PORTAL_OFFLINE_BOOKS__</span></button>
  <button type="button" data-nav="settings"><span class="br-nav-icon">&#9881;</span><span>__PORTAL_SETTINGS__</span></button>
</nav>

<section class="br-settings-view" id="brSettingsView">
  <div class="br-settings-head">
    <button type="button" id="settingsBack">&#8592;</button>
    <h2>__PORTAL_SETTINGS__</h2>
    <span class="br-net-badge offline" id="settingsNet">__OFFLINE__</span>
  </div>
  <div class="br-settings-group">
    <h3>__NETWORK__</h3>
    <div class="br-setting-row"><label for="backendInput">__BACKEND__</label><input type="text" id="backendInput" autocomplete="off"></div>
    <div class="br-setting-row"><label for="keyInput">__API_KEY__</label><input type="password" id="keyInput" autocomplete="off"></div>
    <div class="br-setting-actions">
      <button type="button" class="primary" id="saveConnBtn">__SAVE__</button>
      <button type="button" id="clearCacheBtn">__PORTAL_CLEAR_CACHE__</button>
    </div>
    <p style="font-size:12px;opacity:.65;margin:10px 0 0">__OFFLINE_HINT__</p>
  </div>
  <div class="br-settings-group">
    <h3>__PORTAL_TITLE__</h3>
    <div class="br-setting-row"><label for="refreshIntervalInput">__PORTAL_AUTO_REFRESH__</label><input type="number" id="refreshIntervalInput" min="1" max="1440" step="1" value="30"></div>
    <p style="font-size:12px;opacity:.65;margin:10px 0 0">__PORTAL_AUTO_REFRESH_HINT__</p>
  </div>
  <div class="br-settings-group">
    <h3>__APPEARANCE__</h3>
    <div class="br-setting-row"><label for="fontSizeInput">__FONT_SIZE__</label><input type="range" id="fontSizeInput" min="12" max="32" value="18"><span class="br-value" id="fontSizeValue">18</span></div>
    <div class="br-setting-row"><label for="lineHeightInput">__LINE_HEIGHT__</label><input type="range" id="lineHeightInput" min="12" max="28" value="18"><span class="br-value" id="lineHeightValue">1.8</span></div>
    <div class="br-setting-row"><label for="darkInput">__NIGHT_MODE__</label><input type="checkbox" id="darkInput" style="min-width:24px;min-height:24px"></div>
  </div>
</section>

<div class="br-portal-offline-reader" id="offlineReader">
  <div class="br-offline-toolbar" id="offlineToolbar" aria-label="本地书阅读工具栏">
    <button type="button" id="offlineBack" title="返回书库">&#8592;</button>
    <strong class="br-offline-title" id="offlineTitle"></strong>
    <button type="button" data-offline-action="fontDown" title="缩小字号">A-</button>
    <button type="button" data-offline-action="fontUp" title="放大字号">A+</button>
    <button type="button" data-offline-action="lineDown" title="减小行高">行高-</button>
    <button type="button" data-offline-action="lineUp" title="增大行高">行高+</button>
    <button type="button" data-offline-action="night" title="夜间模式">夜间</button>
    <button type="button" data-offline-action="top" title="回到顶部">顶部</button>
    <button type="button" data-offline-action="bottom" title="去到底部">底部</button>
  </div>
  <div class="br-offline-body" id="offlineBody"></div>
</div>
</div><!-- /appLibraryView -->

<div id="appReaderView" class="app-view">
  <div id="appPanelBackdrop" hidden aria-hidden="true"></div>
  <button type="button" id="appReaderBackBtn" title="返回书库 / Library">&#8592; 书库</button>
  <button type="button" id="appToolbarToggle" aria-label="展开菜单" title="展开菜单">&#8943;</button>
  <div class="br-app-toolbar" id="appReaderToolbar" aria-label="阅读工具栏">
    <button type="button" data-shell-action="library" title="书库">书库</button>
    <button type="button" data-shell-action="toc" title="目录">目录</button>
    <button type="button" data-shell-action="chapterSearch" title="搜索章节">章节</button>
    <button type="button" data-shell-action="search" title="搜索">搜索</button>
    <button type="button" data-shell-action="bookmarks" title="书签">书签</button>
    <button type="button" data-shell-action="notes" title="笔记">笔记</button>
    <button type="button" data-shell-action="highlights" title="高亮">高亮</button>
    <button type="button" data-shell-action="vocab" title="生词">生词</button>
    <button type="button" data-shell-action="speech" title="朗读">朗读</button>
    <button type="button" data-shell-action="progress" title="进度">进度</button>
    <button type="button" data-shell-action="jumpPanel" title="位置跳转">跳转</button>
    <button type="button" data-shell-action="editor" title="浏览器编辑">编辑</button>
    <button type="button" data-shell-action="syncProgress" title="同步阅读进度">同步</button>
    <button type="button" id="appUnlockBtn" data-shell-action="unlockPanel" title="解锁加密书" hidden>解锁</button>
    <button type="button" data-reader-action="fontDown" title="缩小字号">A-</button>
    <button type="button" data-reader-action="fontUp" title="放大字号">A+</button>
    <button type="button" data-reader-action="settings" title="字体设置">字体设置</button>
    <button type="button" data-reader-action="top" title="顶部">顶部</button>
    <button type="button" data-reader-action="bottom" title="底部">底部</button>
    <button type="button" data-shell-action="viewMode" title="阅读模式">模式</button>
    <button type="button" data-reader-action="focus" title="专注模式">专注</button>
    <button type="button" data-reader-action="fullscreen" title="全屏">全屏</button>
    <button type="button" data-shell-action="settings" title="设置">设置</button>
  </div>
  <div class="br-app-settings" id="appReaderSettings" hidden>
    <h3>阅读设置</h3>
    <div class="br-app-setting-row">
      <button type="button" data-reader-action="fontDown">A-</button>
      <button type="button" data-reader-action="fontUp">A+</button>
      <button type="button" data-reader-action="lineDown">行高-</button>
      <button type="button" data-reader-action="lineUp">行高+</button>
    </div>
    <div class="br-theme-picker" id="appThemePicker">
      <label for="appThemeSelect">主题：</label>
      <select id="appThemeSelect" class="br-theme-native" aria-label="主题"></select>
      <button type="button" class="br-theme-trigger" id="appThemeTrigger" aria-haspopup="listbox" aria-expanded="false" aria-label="选择主题"></button>
      <div class="br-theme-list" id="appThemeList" role="listbox" hidden></div>
    </div>
    <div class="br-app-setting-row">
      <button type="button" data-reader-action="themeManager">主题管理</button>
      <button type="button" data-reader-action="settings">字体设置</button>
      <button type="button" data-reader-action="fullWidth">宽屏阅读</button>
      <button type="button" data-reader-action="legacyToolbar">旧版工具栏</button>
    </div>
    <div class="br-app-setting-row">
      <button type="button" data-reader-action="downloadTxt">下载 TXT</button>
      <button type="button" data-reader-action="print">打印 / PDF</button>
      <button type="button" data-shell-action="editor">浏览器编辑</button>
    </div>
    <div class="br-app-setting-row">
      <button type="button" data-reader-action="autoScrollPanel">自动滚动</button>
      <button type="button" data-reader-action="paginationSettings">翻页设置</button>
      <button type="button" data-shell-action="closeSettings">关闭</button>
    </div>
  </div>
  <div class="br-app-settings" id="appSearchPanel" hidden>
    <h3>内容搜索</h3>
    <input type="search" id="appSearchInput" placeholder="输入关键词后自动搜索">
    <ul id="appSearchList"></ul>
    <div class="br-app-setting-row">
      <button type="button" data-reader-action="searchNext">下一个</button>
      <button type="button" data-shell-action="closeSearch">关闭</button>
    </div>
  </div>
  <div class="br-app-settings" id="appUnlockPanel" hidden>
    <h3>解锁加密书</h3>
    <div id="appUnlockMeta">本书未加密或已解锁</div>
    <input type="password" id="appUnlockInput" placeholder="请输入书籍密码" autocomplete="off">
    <div class="br-app-setting-row">
      <button type="button" data-shell-action="unlockBook">解锁</button>
      <button type="button" data-shell-action="closeUnlock">关闭</button>
    </div>
  </div>
  <div class="br-app-settings" id="appJumpPanel" hidden>
    <h3>位置跳转</h3>
    <div id="appJumpMeta">当前位置 0.00%</div>
    <input type="number" id="appJumpInput" min="0" max="100" step="0.01" placeholder="输入 0-100 的百分比">
    <div class="br-app-setting-row">
      <button type="button" data-shell-action="jumpTo">跳转</button>
      <button type="button" data-shell-action="jumpQuick" data-value="25">25%</button>
      <button type="button" data-shell-action="jumpQuick" data-value="50">50%</button>
      <button type="button" data-shell-action="jumpQuick" data-value="75">75%</button>
      <button type="button" id="appMinimapToggle" data-shell-action="minimapToggle">显示缩略图</button>
      <button type="button" data-shell-action="closeJump">关闭</button>
    </div>
  </div>
  <div class="br-app-settings" id="appViewModePanel" hidden>
    <h3>阅读模式</h3>
    <div id="appViewModeMeta">专注：关 · 宽屏：关 · 全屏：关</div>
    <div class="br-app-setting-row">
      <button type="button" id="appFocusToggle" data-shell-action="focusToggle">进入专注模式</button>
      <button type="button" id="appFullWidthToggle" data-shell-action="fullWidthToggle">开启宽屏阅读</button>
      <button type="button" id="appFullscreenToggle" data-shell-action="fullscreenToggle">进入全屏</button>
      <button type="button" data-shell-action="closeViewMode">关闭</button>
    </div>
  </div>
  <div class="br-app-settings" id="appProgressPanel" hidden>
    <h3>阅读进度</h3>
    <div id="appProgressTrack"><div id="appProgressFill"></div></div>
    <div id="appProgressMeta">当前 0%</div>
    <input type="number" id="appProgressJump" min="0" max="100" step="0.1" placeholder="跳转到百分比，例如 50">
    <div class="br-app-setting-row">
      <button type="button" data-shell-action="progressJump">跳转</button>
      <button type="button" data-shell-action="progressSave">保存当前进度</button>
      <button type="button" data-shell-action="progressReload">恢复进度</button>
      <button type="button" data-shell-action="progressSyncSettings">进度同步设置</button>
      <button type="button" id="appProgressSyncToggle" data-shell-action="progressSyncToggle">开启同步</button>
      <button type="button" data-shell-action="closeProgress">关闭</button>
    </div>
    <div class="br-app-progress-sync-settings" id="appProgressSyncSettings" hidden>
      <div class="br-app-setting-line"><span>启用进度同步</span><button type="button" id="appSyncEnabledToggle" data-shell-action="progressSyncToggle">禁用</button></div>
      <div class="br-app-setting-line"><span>同步状态</span><span id="appSyncStatusText">未连接</span></div>
      <div class="br-app-setting-line"><span>服务器地址</span><span id="appSyncServerAddress">检测中…</span></div>
      <div class="br-app-setting-line"><span>连接模式</span><span id="appSyncConnectionMode">检测中…</span></div>
      <div class="br-app-setting-line"><span>上次同步时间</span><span id="appSyncLastTime">从未同步</span></div>
      <div class="br-app-setting-line">
        <span>自动同步间隔</span>
        <select id="appSyncInterval">
          <option value="300000">5 分钟</option>
          <option value="600000">10 分钟</option>
          <option value="1800000">30 分钟</option>
          <option value="3600000">1 小时</option>
          <option value="7200000">2 小时</option>
        </select>
      </div>
      <div class="br-app-setting-row">
        <button type="button" data-shell-action="syncProgress">立即同步</button>
        <button type="button" data-shell-action="progressSyncSettingsClose">关闭</button>
      </div>
    </div>
  </div>
  <div class="br-app-settings" id="appSpeechPanel" hidden>
    <h3>朗读</h3>
    <select id="appSpeechVoice"><option value="">选择语音</option></select>
    <div class="br-app-setting-row">
      <button type="button" id="appSpeechToggle" data-shell-action="speechToggle">开始朗读</button>
      <button type="button" data-shell-action="speechStop">停止</button>
      <button type="button" data-shell-action="closeSpeech">关闭</button>
    </div>
    <label>语速 <input type="range" id="appSpeechRate" min="0.5" max="2" step="0.1" value="1"></label>
    <label>音调 <input type="range" id="appSpeechPitch" min="0.5" max="2" step="0.1" value="1"></label>
    <div id="appSpeechStatus"></div>
  </div>
  <div class="br-app-settings" id="appVocabPanel" hidden>
    <h3>生词本</h3>
    <input id="appVocabWord" placeholder="单词或短语">
    <input id="appVocabTranslation" placeholder="释义（可选）">
    <div class="br-app-setting-row">
      <button type="button" data-shell-action="vocabAdd">加入生词本</button>
      <button type="button" data-shell-action="vocabSync">同步单词本</button>
      <button type="button" data-shell-action="closeVocab">关闭</button>
    </div>
    <ul class="app-annotation-list" id="appVocabList"></ul>
  </div>
  <div class="br-app-settings" id="appHighlightPanel" hidden>
    <h3>高亮与标注</h3>
    <div class="br-app-setting-row">
      <button type="button" data-shell-action="highlightAdd">高亮当前选中文本</button>
      <button type="button" data-reader-action="highlightPrev">上一个</button>
      <button type="button" data-reader-action="highlightNext">下一个</button>
      <button type="button" data-shell-action="closeHighlights">关闭</button>
    </div>
    <ul class="app-annotation-list" id="appHighlightList"></ul>
  </div>
  <div class="br-app-settings" id="appBookmarkPanel" hidden>
    <h3>书签</h3>
    <div class="br-app-setting-row">
      <button type="button" data-shell-action="bookmarkAdd">添加当前位置书签</button>
      <button type="button" data-shell-action="closeBookmarks">关闭</button>
    </div>
    <ul class="app-annotation-list" id="appBookmarkList"></ul>
  </div>
  <div class="br-app-settings" id="appNotePanel" hidden>
    <h3>笔记</h3>
    <textarea id="appNoteInput" rows="3" placeholder="写下阅读想法"></textarea>
    <div class="br-app-setting-row">
      <button type="button" data-shell-action="noteAdd">添加笔记</button>
      <button type="button" data-shell-action="closeNotes">关闭</button>
    </div>
    <ul class="app-annotation-list" id="appNoteList"></ul>
  </div>
  <div class="br-app-settings" id="appTocPanel" hidden>
    <h3>章节目录 · 搜索章节</h3>
    <input type="search" id="appTocSearch" placeholder="输入章节标题搜索并跳转">
    <div id="appTocCount" style="font-size:12px;color:#667085;margin:4px 0"></div>
    <ul id="appTocList"></ul>
    <div class="br-app-setting-row">
      <button type="button" data-shell-action="closeToc">关闭</button>
    </div>
  </div>
  <iframe id="appReaderFrame" title="阅读器"></iframe>
</div>

<div id="libraryStatsModal" class="br-filter-modal">
  <div class="br-filter-panel">
    <div class="br-filter-head">
      <h3>__PORTAL_STATS_TITLE__</h3>
      <button type="button" class="br-filter-close" id="libraryStatsClose" aria-label="__PORTAL_CANCEL__">×</button>
    </div>
    <div id="libraryStatsBody"></div>
  </div>
</div>

<div id="duplicateReviewModal" class="br-filter-modal br-dup-modal">
  <div class="br-dup-panel">
    <div class="br-filter-head">
      <h3>__PORTAL_DUP_TITLE__</h3>
      <button type="button" class="br-filter-close" id="dupReviewClose" aria-label="__PORTAL_CANCEL__">×</button>
    </div>
    <p class="br-filter-desc">__PORTAL_DUP_DESC__</p>
    <div class="br-dup-toolbar">
      <span id="dupReviewSummary"></span>
      <label><input type="checkbox" id="dupDelFile" checked> __PORTAL_DUP_DEL_FILE__</label>
      <span class="br-dup-spacer"></span>
      <button type="button" class="br-dup-danger" id="dupDeleteSelected" disabled>__PORTAL_DUP_DELETE__</button>
    </div>
    <div class="br-dup-layout">
      <div class="br-dup-groups" id="dupGroups"></div>
      <div class="br-dup-members" id="dupMembers"></div>
    </div>
  </div>
</div>
<div id="dupEditorMenu" class="br-dup-editor-menu" hidden>
  <button type="button" data-dup-editor-kind="browser">__PORTAL_DUP_EDIT_BROWSER__</button>
  <button type="button" data-dup-editor-kind="system">__PORTAL_DUP_EDIT_SYSTEM__</button>
</div>

<div id="dupPreviewModal" class="br-filter-modal">
  <div class="br-dup-preview-panel">
    <div class="br-filter-head">
      <h3 id="dupPreviewTitle"></h3>
      <button type="button" class="br-filter-close" id="dupPreviewClose" aria-label="__PORTAL_CANCEL__">×</button>
    </div>
    <div class="br-dup-preview-meta" id="dupPreviewMeta"></div>
    <div class="br-dup-preview-text" id="dupPreviewText"></div>
    <div class="br-dup-preview-actions">
      <button type="button" class="br-dup-preview-btn" id="dupPreviewRead">__PORTAL_DUP_READ__</button>
    </div>
  </div>
</div>

<div id="portalFilterModal" class="br-filter-modal">
  <div class="br-filter-panel">
    <div class="br-filter-head">
      <h3>__PORTAL_FILTER_TITLE__</h3>
      <button type="button" class="br-filter-close" onclick="closePortalFilter()" aria-label="__PORTAL_CANCEL__">×</button>
    </div>
    <p class="br-filter-desc">__PORTAL_FILTER_DESC__</p>
    <label class="br-filter-section" for="portalFilterCategories">__PORTAL_FILTER_CATEGORIES__</label>
    <select id="portalFilterCategories" multiple size="6"></select>
    <label class="br-filter-section">__PORTAL_FILTER_AUTHOR__</label>
    <div class="br-filter-options"><label><input type="radio" name="pfAuthor" value="any" checked> __PORTAL_FILTER_ANY__</label> <label><input type="radio" name="pfAuthor" value="no"> __PORTAL_FILTER_NO__</label> <label><input type="radio" name="pfAuthor" value="has"> __PORTAL_FILTER_HAS__</label></div>
    <label class="br-filter-section">__PORTAL_FILTER_TAGS__</label>
    <div class="br-filter-options"><label><input type="radio" name="pfTags" value="any" checked> __PORTAL_FILTER_ANY__</label> <label><input type="radio" name="pfTags" value="no"> __PORTAL_FILTER_NO__</label> <label><input type="radio" name="pfTags" value="has"> __PORTAL_FILTER_HAS__</label></div>
    <label class="br-filter-section">__PORTAL_FILTER_FILE__</label>
    <div class="br-filter-options"><label><input type="radio" name="pfFile" value="any" checked> __PORTAL_FILTER_ANY__</label> <label><input type="radio" name="pfFile" value="no"> __PORTAL_FILTER_NO__</label> <label><input type="radio" name="pfFile" value="has"> __PORTAL_FILTER_HAS__</label></div>
    <label class="br-filter-section">__PORTAL_FILTER_PINYIN__</label>
    <div class="br-filter-options"><label><input type="radio" name="pfPinyin" value="any" checked> __PORTAL_FILTER_ANY__</label> <label><input type="radio" name="pfPinyin" value="no"> __PORTAL_FILTER_NO__</label> <label><input type="radio" name="pfPinyin" value="has"> __PORTAL_FILTER_HAS__</label></div>
    <label class="br-filter-section" for="portalFilterSizeMin">__PORTAL_FILTER_SIZE__</label>
    <div class="br-filter-inputs"><input type="number" id="portalFilterSizeMin" placeholder="__PORTAL_FILTER_MIN__"><input type="number" id="portalFilterSizeMax" placeholder="__PORTAL_FILTER_MAX__"></div>
    <label class="br-filter-section" for="portalFilterTitleLenMin">__PORTAL_FILTER_TITLE_LEN__</label>
    <div class="br-filter-inputs"><input type="number" id="portalFilterTitleLenMin" min="0" placeholder="__PORTAL_FILTER_MIN__"><input type="number" id="portalFilterTitleLenMax" min="0" placeholder="__PORTAL_FILTER_MAX__"></div>
    <label class="br-filter-section" for="portalFilterAfter">__PORTAL_FILTER_ADDED__</label>
    <div class="br-filter-inputs"><input type="date" id="portalFilterAfter"><input type="date" id="portalFilterBefore"></div>
    <div class="br-filter-actions">
      <button type="button" onclick="resetPortalFilter()">__PORTAL_FILTER_RESET__</button>
      <button type="button" onclick="closePortalFilter()">__PORTAL_CANCEL__</button>
      <button type="button" class="br-filter-primary" onclick="applyPortalFilter()">__PORTAL_FILTER_APPLY__</button>
    </div>
  </div>
</div>
<script>
__APP_RUNTIME_JS__
__DATA_SOURCE_JS__
__APP_ROUTER_JS__
window.__BR_LABELS__ = __LABELS_JSON__;
window.__BR_BOOT_SECRET__ = __SECRET_JSON__;
window.__BR_OFFLINE_MODE__ = __OFFLINE_MODE__;
window.__BR_OFFLINE_BOOKS__ = __OFFLINE_BOOKS_JSON__;
window.__BR_DEFAULT_BACKEND__ = __BACKEND_URL_JSON__;
__TITLE_GUARD_JS__
</script>
<script>
__PORTAL_JS__
</script>
<script>
__PORTAL_MGMT_JS__
</script>
__SCROLL_NAV_HTML__
<script>__SCROLL_NAV_JS__</script>
__STARTUP_GATE_HTML__
<script>__STARTUP_GATE_JS__</script>
</body>
</html>
"""

CATEGORY_CLASSIFIER_JS = r"""
/* 本地上传书籍的分类识别：规则由 Python 端注入，与后端自动分类保持一致。 */
var CATEGORY_RULES = __CATEGORY_RULES__;
function normalizeCategoryText(text) {
    return String(text || '').normalize('NFKC').toLowerCase();
}
function matchesCategoryAlias(source, alias) {
    var value = normalizeCategoryText(alias);
    if (!value) { return false; }
    if (/^[a-z0-9]{1,5}$/.test(value)) {
        var escaped = value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
        return new RegExp('(^|[^a-z0-9])' + escaped + '($|[^a-z0-9])').test(source);
    }
    return source.indexOf(value) >= 0;
}
function classifyCategoriesLocally(title, tags, content) {
    var source = normalizeCategoryText([title || '', tags || '', String(content || '').slice(0, 4000)].join(' '));
    var result = [];
    Object.keys(CATEGORY_RULES).forEach(function (name) {
        var aliases = CATEGORY_RULES[name] || [];
        if (aliases.some(function (alias) { return matchesCategoryAlias(source, alias); })) {
            result.push(name);
        }
    });
    return result.join(',');
}
"""

_PORTAL_JS = r"""
(function () {
    'use strict';
    var L = window.__BR_LABELS__ || {};
    /* 同一套书库 UI：网络模式走 API，离线模式使用生成页面时内嵌的书单 */
    var OFFLINE = window.__BR_OFFLINE_MODE__ === true;
    var OFFLINE_BOOKS = window.__BR_OFFLINE_BOOKS__ || [];
    var KEY_STORE = 'br_api_secret', BACK_STORE = 'br_backend_override';
    /* 书库自动刷新间隔（分钟）：纯浏览器端设置，默认 30，不同步服务端 */
    var REFRESH_KEY = 'br_library_refresh_minutes', REFRESH_DEFAULT = 30;
    var autoRefreshTimer = null;
    /* v2：旧缓存里含真实 path，整体弃用，避免继续在浏览器本地暴露目录。 */
    var CACHE_KEY = 'br_portal_books_v2', CACHE_TIME_KEY = 'br_portal_books_v2_synced_at';
    var DB_NAME = 'br_offline_books', STORE = 'books', INDEX_STORE = 'book_index';
    var PAGE_SIZE = 20;
    var mode = OFFLINE ? 'local' : 'network', books = [], offlineBooks = [], netOnline = false;
    var page = 1, total = 0, keyword = '', reqSeq = 0, searchTimer = null, syncing = false;
    /* 本地书籍管理模式：manageMode=true 时点卡片切换选中而非打开书 */
    var manageMode = false, selectedBooks = Object.create(null);
    var portalFilter = null;
    /* 点击作者触发的精确作者筛选（与 portalFilter 的存在性单选互不冲突） */
    var authorFilter = '';
    /* 书库组织状态只存本浏览器：离线也能用，刷新不丢（筛选 / 排序 / 分组 / 智能书单）。*/
    var FILTER_STORE = 'br_portal_filter_v1', SORT_STORE = 'br_portal_sort_v1',
        GROUP_STORE = 'br_portal_group_v1', SMART_STORE = 'br_portal_smartlists_v1',
        HEADER_SORT_STORE = 'br_portal_header_sort_v1';
    var SORT_KEYS = ['default', 'title', 'author', 'add_date', 'file_size', 'pinyin', 'format', 'recent', 'progress'];
    var GROUP_KEYS = ['none', 'category', 'author', 'tags'];
    var HEADER_SORT_COLS = ['title', 'author', 'format', 'size', 'tags', 'progress', 'add_date'];
    var portalSort = 'default', portalGroup = 'none', smartLists = [];
    /* 文件列表表头排序：全库排序后分页，与 Python 端 _load_books 口径一致。*/
    var headerSort = { column: '', reverse: true };
    /* 整理/分组模式需要全量公开索引；按会话短时缓存，避免每翻一页都重查整库 */
    var organizedIndexCache = null, organizedIndexAt = 0, ORGANIZED_INDEX_TTL = 60000;
    var modalReturnFocus = null;

    function readStore(key, fallback) {
        try {
            var raw = window.localStorage.getItem(key);
            return raw ? JSON.parse(raw) : fallback;
        } catch (e) { return fallback; }
    }
    function writeStore(key, value) {
        try { window.localStorage.setItem(key, JSON.stringify(value)); } catch (e) {}
    }
    function loadOrganizeState() {
        portalFilter = readStore(FILTER_STORE, null);
        portalSort = SORT_KEYS.indexOf(readStore(SORT_STORE, 'default')) >= 0
            ? readStore(SORT_STORE, 'default') : 'default';
        portalGroup = GROUP_KEYS.indexOf(readStore(GROUP_STORE, 'none')) >= 0
            ? readStore(GROUP_STORE, 'none') : 'none';
        var lists = readStore(SMART_STORE, []);
        smartLists = Object.prototype.toString.call(lists) === '[object Array]' ? lists : [];
        var hs = readStore(HEADER_SORT_STORE, null);
        headerSort = (hs && HEADER_SORT_COLS.indexOf(hs.column) >= 0)
            ? { column: hs.column, reverse: hs.reverse !== false }
            : { column: '', reverse: true };
    }

    function clearHeaderSort() {
        if (!headerSort.column) { return; }
        headerSort = { column: '', reverse: true };
        writeStore(HEADER_SORT_STORE, headerSort);
        if (window.BRPortalMgmt && window.BRPortalMgmt.syncFileSortHeaders) {
            window.BRPortalMgmt.syncFileSortHeaders();
        }
    }

    function $(id) { return document.getElementById(id); }
    function setTip(text) { var el = $('tip'); if (el) { el.textContent = text || ''; } }
    function withBusy(btn, fn) {
        if (!btn || btn.disabled) { return; }
        btn.disabled = true;
        btn.setAttribute('aria-busy', 'true');
        var restoreFocus = document.activeElement === btn;
        var done = function () {
            btn.disabled = false;
            btn.removeAttribute('aria-busy');
            if (restoreFocus && btn.focus) { btn.focus(); }
        };
        try {
            var ret = fn();
            if (ret && typeof ret.then === 'function') { ret.then(done, done); }
            else { window.setTimeout(done, 200); }
        } catch (e) { done(); throw e; }
    }
    function safe(fn) { try { return fn(); } catch (e) { return null; } }
    /* 后端公开标识固定为 20 位十六进制（book_identity.book_key_for_path）。
       旧版阅读页只注入 __BR_BOOK_FILE_PATH__、没注入 __BR_BOOK_KEY__ 时，
       IndexedDB 缓存会把书名当成 id；若不校验就拼 /reader?book=<书名>，
       后端必然返回「无法打开该书籍：文件不存在或不在书库中」。 */
    function isBackendBookKey(v) {
        return /^[0-9a-f]{20}$/i.test(String(v == null ? '' : v).trim());
    }
    /* 书库点书即记历史：阅读页自己写的历史在 file:// 书库 + http:// iframe 的跨源
       场景下会落进 iframe 的 localStorage，父页面读不到；简化面板更是完全不写。
       这里统一在本地书库侧落一条，保证离线/网络版都能在阅读历史里找到。 */
    function recordReadingHistory(b) {
        b = b || {};
        var bk = String(b.book_key || b.id || '');
        if (!bk) { return; }
        var ds = window.BRDataSource.local;
        var hist = ds.history().filter(function (x) {
            return String(x.bookId || x.id || '') !== bk;
        });
        hist.unshift({
            id: String(Date.now()),
            title: String(b.title || b.novel_title || b.name || bk),
            type: 'network', bookId: bk, readTime: Date.now(),
            reader_url: String(b.reader_url || '')
        });
        ds.saveHistory(hist.slice(0, 50));
    }
    var loadingTimer = null;
    function scheduleHideLoading(ms) {
        if (loadingTimer) { clearTimeout(loadingTimer); }
        loadingTimer = setTimeout(hideLoading, ms);
    }
    function showLoading(title) {
        var mask = $('brLoadingMask');
        if (!mask) { return; }
        var text = $('brLoadingText');
        if (text) {
            var prefix = L.portal_loading || '正在打开书籍';
            var base = title ? (prefix + '《' + title + '》…') : (prefix + '…');
            text.textContent = base;
            /* 静默去重时后端生成整页会慢一些，明确告知用户，避免误以为卡死。
               离线页没有后端健康接口，healthInfo() 会静默返回空对象。 */
            try {
                if (window.BRDataSource && window.BRDataSource.http &&
                    typeof window.BRDataSource.http.healthInfo === 'function') {
                    window.BRDataSource.http.healthInfo().then(function (info) {
                        if (mask.style.display === 'flex' && info && info.dedup_active) {
                            text.textContent = base + ' 当前正在批量去重，内容生成会稍慢，请稍等一会';
                        }
                    });
                }
            } catch (e) {}
        }
        mask.style.display = 'flex';
        /* 兜底：后端异常或 iframe 始终不触发 load 时，不能把用户永久挡在遮罩后。 */
        scheduleHideLoading(15000);
    }
    function hideLoading() {
        if (loadingTimer) { clearTimeout(loadingTimer); loadingTimer = null; }
        var mask = $('brLoadingMask');
        if (mask) { mask.style.display = 'none'; }
    }
    function openWithFrame(opener) {
        var frame = document.getElementById('appReaderFrame');
        var before = frame ? String(frame.src || '') : '';
        opener();
        if (!frame) { scheduleHideLoading(300); return; }
        if (String(frame.src || '') !== before) {
            frame.addEventListener('load', hideLoading, { once: true });
        } else {
            /* 同一 src 重复点击不会再触发 load，短延时后收起遮罩。 */
            scheduleHideLoading(400);
        }
    }
    /* URL/密钥逻辑统一由 BRAppRuntime 提供，网络/离线差异不再散落在页面逻辑里 */
    function backend() { return window.BRAppRuntime.backend(); }
    function key() { return window.BRAppRuntime.key(); }
    function withKey(url) { return window.BRAppRuntime.withKey(url); }
    function headers() { return window.BRAppRuntime.apiHeaders(); }
    function paintNet() {
        ['netBadge', 'settingsNet'].forEach(function (id) {
            var el = $(id); if (!el) { return; }
            el.textContent = netOnline ? L.online : L.offline;
            el.className = 'br-net-badge ' + (netOnline ? 'online' : 'offline');
        });
        var tip = $('tip');
        if (tip) {
            var current = tip.textContent.trim();
            var loading = L.portal_loading || '加载中';
            var isStatusTip = !current || current === L.portal_online_tip
                || current === L.portal_offline_tip || current.indexOf(loading) >= 0;
            if (isStatusTip) { tip.textContent = netOnline ? L.portal_online_tip : L.portal_offline_tip; }
        }
    }
    function isStatusTipText(text) {
        var current = String(text || '').trim();
        var loading = L.portal_loading || '加载中';
        return !current || current === L.portal_online_tip || current === L.portal_offline_tip
            || current.indexOf(loading) >= 0;
    }
    function setLoadingTip() {
        var tip = $('tip');
        if (tip && isStatusTipText(tip.textContent)) { tip.textContent = (L.portal_loading || '加载中') + '…'; }
    }
    function restoreTipAfterLoad() {
        var tip = $('tip');
        var loading = L.portal_loading || '加载中';
        if (tip && tip.textContent.indexOf(loading) >= 0) { paintNet(); }
    }
    function checkNet() {
        if (!backend()) { netOnline = false; paintNet(); return Promise.resolve(false); }
        var wasOnline = netOnline;
        return window.BRDataSource.http.health()
            .then(function (online) { netOnline = online; return online; })
            .catch(function () { netOnline = false; return false; })
            .then(function () {
                paintNet();
                if (window.BRSyncQueue) { window.BRSyncQueue.onReconnect(wasOnline, netOnline); }
                return netOnline;
            });
    }

    /* ---------- 数据层：服务端分页 + 服务端全库搜索 ----------
       旧版只请求 /api/books?page=1&page_size=200，再对这 200 本做前端过滤，
       书库超过 200 本时后面的书永远搜不到。现在每页固定 20 条，关键词交给
       后端 q（LIKE 全库 title/author/pinyin/tags/format/metadata/path），
       离线时对本地完整书单做同样的过滤与分页。 */
    function keywordOf() {
        return (($('searchInput') || {}).value || '').trim();
    }
    function pfSetRadio(name, value) {
        var inputs = document.getElementsByName(name);
        for (var i = 0; i < inputs.length; i++) {
            if (inputs[i].value === value) { inputs[i].checked = true; }
        }
    }
    function pfGetRadio(name) {
        var inputs = document.getElementsByName(name);
        for (var i = 0; i < inputs.length; i++) {
            if (inputs[i].checked) { return inputs[i].value; }
        }
        return 'any';
    }
    function openPortalFilter() {
        modalReturnFocus = document.activeElement;
        var f = portalFilter || {};
        pfSetRadio('pfAuthor', f.author || 'any');
        pfSetRadio('pfTags', f.tags || 'any');
        pfSetRadio('pfFile', f.file || 'any');
        pfSetRadio('pfPinyin', f.pinyin || 'any');
        $('portalFilterSizeMin').value = f.size_min || '';
        $('portalFilterSizeMax').value = f.size_max || '';
        $('portalFilterTitleLenMin').value = f.title_len_min || '';
        $('portalFilterTitleLenMax').value = f.title_len_max || '';
        $('portalFilterAfter').value = f.added_after || '';
        $('portalFilterBefore').value = f.added_before || '';
        var sel = $('portalFilterCategories');
        var current = f.categories || [];
        window.BRDataSource.http.distinctCategories().then(function (d) {
            var values = (d && d.values) || (d && d.data && d.data.values) || [];
            if (!values.length) { values = ['__no_category__']; }
            sel.innerHTML = '';
            values.forEach(function (name) {
                var opt = document.createElement('option');
                opt.value = name;
                opt.textContent = name === '__no_category__' ? (L.portal_no_category || '无分类') : name;
                opt.selected = current.indexOf(name) >= 0;
                sel.appendChild(opt);
            });
            $('portalFilterModal').classList.add('open');
        }).catch(function () {
            var opt = document.createElement('option');
            opt.value = '__no_category__';
            opt.textContent = L.portal_no_category || '无分类';
            sel.innerHTML = '';
            sel.appendChild(opt);
            $('portalFilterModal').classList.add('open');
        });
    }
    function closePortalFilter() {
        var modal = $('portalFilterModal');
        if (!modal || !modal.classList.contains('open')) { return; }
        modal.classList.remove('open');
        if (modalReturnFocus && document.contains(modalReturnFocus) && modalReturnFocus.focus) { modalReturnFocus.focus(); }
        modalReturnFocus = null;
    }
    function setAuthorFilter(name, reload) {
        var clean = String(name || '').trim();
        authorFilter = (clean && window.BRPortalIsUnknownAuthor(clean)) ? '__unknown__' : clean;
        var bar = $('authorFilterBar'), label = $('authorFilterName');
        if (bar) { bar.style.display = authorFilter ? 'flex' : 'none'; }
        if (label) { label.textContent = authorFilter === '__unknown__' ? '未知作者' : authorFilter; }
        if (reload !== false) { loadBooks(1); }
    }
    window.BRPortalIsUnknownAuthor = function (name) {
        var v = String(name == null ? '' : name).trim().toLowerCase();
        return PORTAL_UNKNOWN_AUTHORS.indexOf(v) >= 0 || v === '—' || v === '-';
    };
    window.BRPortalFilterAuthor = function (name) {
        var clean = String(name || '').trim();
        if (!clean || clean === '—' || clean === '-') { clean = '未知作者'; }
        keyword = '';
        var si = $('searchInput');
        if (si) { si.value = ''; }
        setAuthorFilter(clean);
        safe(function () { window.scrollTo(0, 0); });
    };
    window.BRPortalAuthorTip = L.portal_author_tip || '点击筛选该作者全部书籍';

    function resetPortalFilter() {
        portalFilter = null;
        setAuthorFilter('', false);
        writeStore(FILTER_STORE, null);
        closePortalFilter();
        loadBooks(1);
    }
    function applyPortalFilter() {
        var sel = $('portalFilterCategories');
        var categories = [];
        if (sel) {
            Array.prototype.forEach.call(sel.selectedOptions || [], function (opt) { categories.push(opt.value); });
        }
        portalFilter = {
            categories: categories,
            author: pfGetRadio('pfAuthor'),
            tags: pfGetRadio('pfTags'),
            file: pfGetRadio('pfFile'),
            pinyin: pfGetRadio('pfPinyin'),
            size_min: $('portalFilterSizeMin').value,
            size_max: $('portalFilterSizeMax').value,
            title_len_min: $('portalFilterTitleLenMin').value,
            title_len_max: $('portalFilterTitleLenMax').value,
            added_after: $('portalFilterAfter').value,
            added_before: $('portalFilterBefore').value
        };
        writeStore(FILTER_STORE, portalFilter);
        closePortalFilter();
        loadBooks(1);
    }
    document.addEventListener('keydown', function (e) {
        if (e.key === 'Escape') { closePortalFilter(); closeLibraryStats(); closeDuplicateReview(); }
    });
    // 弹窗按钮使用内联 onclick，需要把处理函数挂到全局作用域
    window.openPortalFilter = openPortalFilter;
    window.closePortalFilter = closePortalFilter;
    window.resetPortalFilter = resetPortalFilter;
    window.applyPortalFilter = applyPortalFilter;
    function pickItems(d) {
        if (Array.isArray(d)) { return d; }
        if (!d) { return []; }
        var candidates = [d.items, d.results, d.data];
        for (var i = 0; i < candidates.length; i++) {
            if (Array.isArray(candidates[i])) { return candidates[i]; }
            if (candidates[i] && Array.isArray(candidates[i].items)) { return candidates[i].items; }
        }
        return [];
    }
    function cachedBooks() {
        return safe(function () { return JSON.parse(localStorage.getItem(CACHE_KEY) || '[]'); }) || [];
    }
    function matchLocal(b, kw) {
        if (!kw) { return true; }
        var hay = [b.title, b.novel_title, b.name, b.book_name, b.author, b.pinyin, b.tags, b.categories]
            .map(function (v) { return v == null ? '' : String(v); }).join(' ').toLowerCase();
        return hay.indexOf(kw.toLowerCase()) >= 0;
    }
    /* 与后端 _build_library_filter_conditions 同口径的客户端筛选，
       供整理/分组模式与离线兜底使用（含书名字数：去空白后字符数，含标点）。 */
    var PORTAL_UNKNOWN_AUTHORS = ['', '未知作者', 'unknown', 'unknown author', 'none', 'null'];
    function matchPortalFilter(b, f) {
        if (!f) { return true; }
        var title = String(b.title || b.novel_title || b.name || '');
        var titleLen = title.replace(/\s+/g, '').length;
        var minLen = parseInt(f.title_len_min, 10), maxLen = parseInt(f.title_len_max, 10);
        if (!isNaN(minLen) && titleLen < minLen) { return false; }
        if (!isNaN(maxLen) && titleLen > maxLen) { return false; }
        var author = String(b.author || '').toLowerCase();
        var unknownAuthor = PORTAL_UNKNOWN_AUTHORS.indexOf(author) >= 0;
        if (f.author === 'no' && !unknownAuthor) { return false; }
        if (f.author === 'has' && unknownAuthor) { return false; }
        var tags = String(b.tags || '');
        if (f.tags === 'no' && tags) { return false; }
        if (f.tags === 'has' && !tags) { return false; }
        var pinyin = String(b.pinyin || '');
        if (f.pinyin === 'no' && pinyin) { return false; }
        if (f.pinyin === 'has' && !pinyin) { return false; }
        var size = Number(b.file_size || b.size || 0);
        if (f.file === 'no' && size > 0) { return false; }
        if (f.file === 'has' && size <= 0) { return false; }
        var sizeMin = parseFloat(f.size_min), sizeMax = parseFloat(f.size_max);
        if (!isNaN(sizeMin) && size < sizeMin * 1024 * 1024) { return false; }
        if (!isNaN(sizeMax) && size > sizeMax * 1024 * 1024) { return false; }
        var added = String(b.add_date || '');
        if (f.added_after && added < String(f.added_after) + 'T00:00:00') { return false; }
        if (f.added_before && added.slice(0, 10) > String(f.added_before)) { return false; }
        var cats = f.categories || [];
        if (cats.length) {
            var bookCats = String(b.categories || '').split(',').map(function (x) { return x.trim(); }).filter(Boolean);
            var any = cats.some(function (c) {
                return c === '__no_category__' ? !bookCats.length : bookCats.indexOf(c) >= 0;
            });
            if (!any) { return false; }
        }
        return true;
    }
    function sliceLocal(all) {
        var filtered = (all || []).filter(function (b) {
            if (authorFilter === '__unknown__') {
                if (PORTAL_UNKNOWN_AUTHORS.indexOf(String(b.author || '').trim().toLowerCase()) < 0) { return false; }
            } else if (authorFilter && String(b.author || '').trim() !== authorFilter) { return false; }
            return matchLocal(b, keyword) && matchPortalFilter(b, portalFilter);
        });
        total = filtered.length;
        var pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
        if (page > pages) { page = pages; }
        return filtered.slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE);
    }
    function slimBook(b) {
        /* 保留拼音/标签，让离线搜索与后端 q 的匹配范围尽量一致；
           metadata（章节正文）体积过大，不写入 localStorage。 */
        return {
            book_key: b.book_key || '', book_id: b.book_id || '',
            reader_url: b.reader_url || '',
            title: b.title || b.novel_title || b.name || '',
            author: b.author || '', format: b.format || '', status: b.status || '',
            pinyin: b.pinyin || '', tags: b.tags || '', categories: b.categories || '',
            file_size: Number(b.file_size || 0),
            reading_progress: Number(b.reading_progress || 0),
            add_date: b.add_date || ''
        };
    }
    function mergeCache(items) {
        if (!items || !items.length) { return; }
        safe(function () {
            var all = cachedBooks(), index = {};
            all.forEach(function (b, i) { index[String(b.book_key || b.title || i)] = i; });
            items.forEach(function (b) {
                var slim = slimBook(b), k = String(slim.book_key || slim.title);
                if (index[k] === undefined) { index[k] = all.length; all.push(slim); }
                else { all[index[k]] = slim; }
            });
            localStorage.setItem(CACHE_KEY, JSON.stringify(all));
        });
    }
    /* 后台一次拉取全量「精简书单」写入 IndexedDB：主列表仍是每页 20 条的
       服务端分页，这一步只保证后端关闭后离线书库/离线搜索覆盖全部书籍。
       走 /api/portal/books/index（后端只返回公开字段，不含 path/metadata），10 分钟节流；
       localStorage 只留少量「已浏览页」兜底，避免上万本书超出配额。 */
    function syncOfflineIndex() {
        if (syncing || !netOnline) { return; }
        var last = parseInt(safe(function () { return localStorage.getItem(CACHE_TIME_KEY); }) || '0', 10) || 0;
        if (Date.now() - last < 10 * 60 * 1000) { return; }
        syncing = true;
        window.BRDataSource.http.bookIndex()
            .then(function (d) {
                var items = pickItems(d);
                return items.length ? saveBookIndex(items.map(indexRecord)) : false;
            })
            .then(function (ok) {
                if (ok) { safe(function () { localStorage.setItem(CACHE_TIME_KEY, String(Date.now())); }); }
            })
            .catch(function () {})
            .then(function () { syncing = false; });
    }
    function renderOfflineFallback(seq) {
        return readBookIndex().then(function (list) {
            if (seq !== reqSeq) { return; }
            if (!list.length) { list = cachedBooks(); }
            /* 最后兜底：file:// 生成页内嵌的书单（离线生成时写入的真实服务端书） */
            if (!list.length && OFFLINE_BOOKS && OFFLINE_BOOKS.length) { list = OFFLINE_BOOKS.slice(); }
            render(sliceLocal(list), total);
            renderRecentStrip();
        });
    }
    /* ---------- 继续阅读：最近有进度的书，一击回到上次位置 ---------- */
    function renderRecentFromBooks(list) {
        var section = $('recentSection'), strip = $('recentStrip');
        if (!section || !strip) { return; }
        var items = (list || []).filter(function (b) {
            return b && Number(b.reading_progress || 0) > 0;
        }).sort(function (a, b) {
            return String(b.updated_at || '').localeCompare(String(a.updated_at || ''));
        }).slice(0, 6);
        strip.innerHTML = '';
        items.forEach(function (b) { strip.appendChild(makeCard(b)); });
        section.style.display = items.length ? 'block' : 'none';
    }

    function renderRecentStrip() {
        var section = $('recentSection'), strip = $('recentStrip');
        if (!section || !strip) { return; }
        var emptyEl = $('empty');
        if (mode !== 'local' && emptyEl && window.getComputedStyle(emptyEl).display !== 'none') {
            section.style.display = 'none';
            return;
        }
        if (mode === 'history') { section.style.display = 'none'; return; }
        if (mode === 'local') {
            var hist = safe(function () { return window.BRDataSource.local.history() || []; }) || [];
            var items = hist.slice(0, 6).map(function (h) {
                return {
                    book_key: String(h.bookId || h.id || ''),
                    title: String(h.title || ''),
                    author: '',
                    reading_progress: 0,
                    reader_url: String(h.reader_url || '')
                };
            }).filter(function (b) { return b.book_key; });
            strip.innerHTML = '';
            items.forEach(function (b) { strip.appendChild(makeCard(b)); });
            section.style.display = items.length ? 'block' : 'none';
            return;
        }
        if (!window.BRDataSource || !window.BRDataSource.http) { return; }
        if (organizedIndexCache && Date.now() - organizedIndexAt < ORGANIZED_INDEX_TTL) {
            renderRecentFromBooks(pickItems(organizedIndexCache));
            return;
        }
        window.BRDataSource.http.bookIndex().then(function (d) {
            if (typeof d === 'string') { d = safe(function () { return JSON.parse(d); }) || {}; }
            organizedIndexCache = d;
            organizedIndexAt = Date.now();
            renderRecentFromBooks(pickItems(d));
        }).catch(function () { section.style.display = 'none'; });
    }

    /* ---------- 整理与分组：全量索引排序 / 分组 + 智能书单 ---------- */
    function sortItems(items) {
        var arr = (items || []).slice();
        if (portalSort === 'recent') {
            arr.sort(function (a, b) {
                return String(b.updated_at || '').localeCompare(String(a.updated_at || ''));
            });
        } else if (portalSort === 'progress') {
            arr.sort(function (a, b) {
                return Number(b.reading_progress || 0) - Number(a.reading_progress || 0);
            });
        } else if (portalSort !== 'default') {
            arr.sort(function (a, b) {
                var x = a[portalSort] == null ? '' : a[portalSort];
                var y = b[portalSort] == null ? '' : b[portalSort];
                if (portalSort === 'file_size') { return Number(y) - Number(x); }
                return String(x).localeCompare(String(y), 'zh-CN');
            });
        }
        return arr;
    }

    function groupKeyOf(book) {
        if (portalGroup === 'category') {
            var cats = String(book.categories || '').split(',').map(function (x) { return x.trim(); }).filter(Boolean);
            return cats.length ? cats[0] : (L.portal_no_category || '无分类');
        }
        if (portalGroup === 'author') {
            return String(book.author || '').trim() || (L.portal_unknown_author || '未知作者');
        }
        if (portalGroup === 'tags') {
            var tags = String(book.tags || '').split(',').map(function (x) { return x.trim(); }).filter(Boolean);
            return tags.length ? tags[0] : (L.portal_no_tags || '无标签');
        }
        return '';
    }

    function renderGrouped(items) {
        var grid = $('bookGrid');
        if (!grid) { return; }
        var sorted = sortItems(items);
        total = sorted.length;
        var pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
        if (page > pages) { page = pages; }
        var paged = sorted.slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE);
        grid.innerHTML = '';
        var groups = Object.create(null), order = [];
        paged.forEach(function (b) {
            var key = groupKeyOf(b) || (L.portal_ungrouped || '未分组');
            if (!groups[key]) { groups[key] = []; order.push(key); }
            groups[key].push(b);
        });
        order.forEach(function (key) {
            var head = document.createElement('div');
            head.className = 'br-group-head';
            head.textContent = key + ' (' + groups[key].length + ')';
            grid.appendChild(head);
            groups[key].forEach(function (b) { grid.appendChild(makeCard(b)); });
        });
        var count = $('bookCount');
        if (count) { count.textContent = (L.portal_found || '%d').replace('%d', sorted.length); }
        var empty = $('empty');
        if (empty) { empty.style.display = sorted.length ? 'none' : 'flex'; }
        renderPager(pages);
        if (window.BRPortalMgmt) { window.BRPortalMgmt.afterRender(paged); }
    }

    function loadOrganizedBooks() {
        setLoadingTip();
        var indexPromise = (organizedIndexCache && Date.now() - organizedIndexAt < ORGANIZED_INDEX_TTL)
            ? Promise.resolve(organizedIndexCache)
            : window.BRDataSource.http.bookIndex().then(function (d) {
                if (typeof d === 'string') { d = safe(function () { return JSON.parse(d); }) || {}; }
                organizedIndexCache = d;
                organizedIndexAt = Date.now();
                return d;
            });
        return indexPromise.then(function (d) {
            var list = pickItems(d);
            if (authorFilter === '__unknown__') {
                list = list.filter(function (b) {
                    return PORTAL_UNKNOWN_AUTHORS.indexOf(String(b.author || '').trim().toLowerCase()) >= 0;
                });
            } else if (authorFilter) {
                list = list.filter(function (b) { return String(b.author || '').trim() === authorFilter; });
            }
            if (keyword) { list = list.filter(function (b) { return matchLocal(b, keyword); }); }
            list = list.filter(function (b) { return matchPortalFilter(b, portalFilter); });
            renderGrouped(list);
            renderRecentStrip();
            restoreTipAfterLoad();
        }).catch(function () {
            setTip(L.portal_group_failed || '分组加载失败');
        });
    }

    function refreshSmartListOptions() {
        var sel = $('portalSmartList');
        if (!sel) { return; }
        sel.innerHTML = '';
        var emptyOption = document.createElement('option');
        emptyOption.value = '';
        emptyOption.textContent = L.portal_smart_select || '选择书单';
        sel.appendChild(emptyOption);
        smartLists.forEach(function (item) {
            var option = document.createElement('option');
            option.value = item.name;
            option.textContent = item.name;
            sel.appendChild(option);
        });
    }

    function applyOrganizeControls() {
        var sortSel = $('portalSort'), groupSel = $('portalGroup');
        if (sortSel && !sortSel.options.length) {
            SORT_KEYS.forEach(function (key) {
                var option = document.createElement('option');
                option.value = key;
                option.textContent = L['portal_sort_' + key] || key;
                sortSel.appendChild(option);
            });
        }
        if (groupSel && !groupSel.options.length) {
            GROUP_KEYS.forEach(function (key) {
                var option = document.createElement('option');
                option.value = key;
                option.textContent = L['portal_group_' + key] || key;
                groupSel.appendChild(option);
            });
        }
        if (sortSel) { sortSel.value = portalSort; }
        if (groupSel) { groupSel.value = portalGroup; }
        refreshSmartListOptions();
    }

    function saveSmartList() {
        var name = window.prompt(L.portal_smart_name || '书单名称', '');
        if (!name) { return; }
        smartLists = smartLists.filter(function (x) { return x.name !== name; });
        smartLists.push({ name: name, filter: portalFilter, sort: portalSort });
        writeStore(SMART_STORE, smartLists);
        refreshSmartListOptions();
        var sel = $('portalSmartList');
        if (sel) { sel.value = name; }
        setTip((L.portal_smart_saved || '已保存书单') + '：' + name);
    }

    function applySmartList() {
        var sel = $('portalSmartList');
        var name = sel ? sel.value : '';
        var found = smartLists.filter(function (x) { return x.name === name; })[0];
        if (!found) { return; }
        portalFilter = found.filter || null;
        portalSort = SORT_KEYS.indexOf(found.sort) >= 0 ? found.sort : 'default';
        setAuthorFilter('', false);
        clearHeaderSort();
        writeStore(FILTER_STORE, portalFilter);
        writeStore(SORT_STORE, portalSort);
        applyOrganizeControls();
        loadBooks(1);
    }

    function deleteSmartList() {
        var sel = $('portalSmartList');
        var name = sel ? sel.value : '';
        if (!name) { return; }
        smartLists = smartLists.filter(function (x) { return x.name !== name; });
        writeStore(SMART_STORE, smartLists);
        refreshSmartListOptions();
        setTip((L.portal_smart_deleted || '已删除书单') + '：' + name);
    }

    function loadBooks(targetPage) {
        if (typeof targetPage === 'number') { page = Math.max(1, targetPage); }
        keyword = keywordOf();
        var seq = ++reqSeq;
        if (mode === 'history') { return renderHistory(); }
        if (mode === 'local') { return loadLocalBooksView(); }
        /* 「网络书籍」列表始终以服务端为准：页面虽由 Python 以 file:// 生成、
           OFFLINE 标志为 true，但只要后端在线，就应显示真实服务端书库（book_key 正确），
           否则用户拿到的是生成时内嵌的旧书单/IndexedDB 缓存，book_key 与后端不符，
           点书拼 /reader?book=<key> 会报「书籍不存在」。仅后端不可达时才在
           checkNet 分支里降级到本地缓存。 */
        return checkNet().then(function (online) {
            if (!online) {
                netOnline = false; paintNet();
                return renderOfflineFallback(seq);
            }
            setLoadingTip();
            if (!headerSort.column &&
                (portalGroup !== 'none' || portalSort === 'recent' || portalSort === 'progress')) {
                return loadOrganizedBooks();
            }
            return window.BRDataSource.http.listBooks(page, PAGE_SIZE, keyword, portalFilter, portalSort, headerSort, authorFilter)
                .then(function (d) {
                    if (seq !== reqSeq) { return; }   /* 丢弃快速翻页/输入时的过期响应 */
                    var items = pickItems(d);
                    var n = parseInt(d && d.total, 10);
                    total = isNaN(n) ? items.length : n;
                    books = items;
                    mergeCache(items);
                    render(items, total);
                    renderRecentStrip();
                    restoreTipAfterLoad();
                    syncOfflineIndex();
                })
                .catch(function () {
                    if (seq !== reqSeq) { return; }
                    netOnline = false; paintNet();
                    return renderOfflineFallback(seq);
                });
        });
    }
    window.BRPortalRefresh = loadBooks;
    window.BRPortalHeaderSort = function () {
        return { column: headerSort.column, reverse: headerSort.reverse };
    };
    window.BRPortalSetHeaderSort = function (column, reverse) {
        headerSort = HEADER_SORT_COLS.indexOf(column) >= 0
            ? { column: column, reverse: !!reverse }
            : { column: '', reverse: true };
        writeStore(HEADER_SORT_STORE, headerSort);
        organizedIndexCache = null;
        return loadBooks(1);
    };

    /* ---------- 离线书籍：IndexedDB 中缓存的正文 ---------- */
    function openDB() {
        return new Promise(function (resolve, reject) {
            if (!window.indexedDB) { reject(new Error('no-idb')); return; }
            /* v3：旧 book_index 记录里带真实 path，升级时清空后从公开接口重建。 */
            var req = indexedDB.open(DB_NAME, 3);
            req.onupgradeneeded = function () {
                var db = req.result;
                if (!db.objectStoreNames.contains(STORE)) { db.createObjectStore(STORE, { keyPath: 'id' }); }
                if (!db.objectStoreNames.contains(INDEX_STORE)) { db.createObjectStore(INDEX_STORE, { keyPath: 'id' }); }
                else if (req.oldVersion < 3) {
                    try { req.transaction.objectStore(INDEX_STORE).clear(); } catch (e) {}
                }
            };
            req.onsuccess = function () { resolve(req.result); };
            req.onerror = function () { reject(req.error); };
        });
    }
    function indexRecord(b) {
        var s = slimBook(b);
        s.id = String(s.book_key || s.title || Math.random());
        return s;
    }
    function saveBookIndex(items) {
        return openDB().then(function (db) {
            return new Promise(function (resolve) {
                var tx = db.transaction(INDEX_STORE, 'readwrite');
                tx.objectStore(INDEX_STORE).put({ id: 'all', items: items });
                tx.oncomplete = function () { db.close(); resolve(true); };
                tx.onerror = function () { db.close(); resolve(false); };
            });
        }).catch(function () { return false; });
    }
    function readBookIndex() {
        return openDB().then(function (db) {
            return new Promise(function (resolve) {
                var tx = db.transaction(INDEX_STORE, 'readonly');
                var req = tx.objectStore(INDEX_STORE).get('all');
                req.onsuccess = function () { db.close(); resolve((req.result && req.result.items) || []); };
                req.onerror = function () { db.close(); resolve([]); };
            });
        }).catch(function () { return []; });
    }
    /* 本地书籍 = IndexedDB 中缓存/上传的书 + 离线页生成时内嵌的书 */
    function collectLocalBooks() {
        var embedded = (OFFLINE_BOOKS || []).map(function (b) {
            return {
                book_key: b.book_key || '', book_id: b.book_id || b.book_key || '',
                title: b.title || '', author: b.author || '', format: b.format || '',
                status: b.status || '', pinyin: b.pinyin || '', tags: b.tags || '',
                reader_url: b.reader_url || '', savedAt: 0, _blob: null
            };
        });
        return window.BRDataSource.local.listBooks().then(function (records) {
            var map = {};
            records.forEach(function (r) {
                var k = String(r.book_key || r.id || '');
                if (!k) { return; }
                map[k] = {
                    book_key: k, book_id: r.book_id || k,
                    title: r.title || k, author: r.author || '',
                    format: r.format || '', status: r.synced ? (L.synced || '已同步') : '',
                    pinyin: r.pinyin || '', tags: r.tags || '',
                    reader_url: r.reader_url || ('indexeddb:' + k),
                    savedAt: r.savedAt || 0, _blob: r.blob || null,
                    /* 只有 key 合法且 path 非空，后端才可能用 /reader?book= 打开。
                       旧缓存缺 __BR_BOOK_KEY__ 时 key 退化为书名（path 仍非空），
                       这类记录必须按纯本地书走简化面板，否则必然 404。 */
                    _hasPath: !!r.path && isBackendBookKey(k)
                };
            });
            embedded.forEach(function (b) {
                if (!b.book_key) { return; }
                if (!map[b.book_key]) { map[b.book_key] = b; return; }
                /* 生成页内嵌书单带真实的 file:// reader_url；IndexedDB 缓存记录常用
                   indexeddb: 占位符覆盖它，导致点书进「简化面板」而非 iframe 完整菜单。
                   只要内嵌书单里有真实 file:// url，就优先采用，保证菜单与网络版一致。 */
                var ref = String(b.reader_url || '');
                var cur = String(map[b.book_key].reader_url || '');
                if (ref.indexOf('file:') === 0 && cur.indexOf('file:') !== 0) {
                    map[b.book_key].reader_url = ref;
                }
            });
            return Object.keys(map).map(function (k) { return map[k]; })
                .sort(function (a, b) { return (b.savedAt || 0) - (a.savedAt || 0); });
        }).catch(function () { return embedded; });
    }
    function loadLocalBooksView() {
        return collectLocalBooks().then(function (list) {
            offlineBooks = list;
            render(sliceLocal(list), total);
            renderRecentStrip();
        });
    }
    function renderHistory() {
        var history = window.BRDataSource.local.history();
        return collectLocalBooks().then(function (local) {
            var map = {};
            local.forEach(function (b) { map[b.book_key] = b; });
            var items = history.map(function (h) {
                var k = String(h.bookId || h.id || '');
                var b = map[k] || {};
                var ts = h.readTime || h.lastReadTime || 0;
                return {
                    book_key: k, book_id: b.book_id || k,
                    title: h.title || b.title || k, author: b.author || '',
                    format: b.format || '',
                    status: ts ? new Date(ts).toLocaleString() : '',
                    pinyin: b.pinyin || '', tags: b.tags || '',
                    reader_url: h.reader_url || b.reader_url || (b.book_key ? ('indexeddb:' + k) : ''), _blob: b._blob || null
                };
            });
            render(sliceLocal(items), total);
        });
    }

    function loadOfflineBooks() {
        return openDB().then(function (db) {
            return new Promise(function (resolve) {
                var tx = db.transaction(STORE, 'readonly');
                var req = tx.objectStore(STORE).getAll();
                req.onsuccess = function () { offlineBooks = req.result || []; db.close(); resolve(); };
                req.onerror = function () { offlineBooks = []; db.close(); resolve(); };
            });
        }).catch(function () { offlineBooks = []; }).then(function () {
            /* 只在离线标签页渲染；init 时预加载不得覆盖在线分页结果 */
            if (mode === 'offline') { render(sliceLocal(offlineBooks), total); }
        });
    }
    function openOfflineBook(id, b) {
        b = b || {};
        /* 依次尝试：新缓存主键(book_key)、旧缓存主键(book_id)。 */
        var candidates = [], seen = {};
        function addCandidate(v) {
            v = v == null ? '' : String(v);
            if (v && !seen[v]) { seen[v] = 1; candidates.push(v); }
        }
        addCandidate(b.book_key || id);
        addCandidate(b.book_id);
        addCandidate(id);
        return openDB().then(function (db) {
            return new Promise(function (resolve) {
                var tx = db.transaction(STORE, 'readonly');
                var store = tx.objectStore(STORE), found = null;
                candidates.forEach(function (key) {
                    var req = store.get(key);
                    req.onsuccess = function () { if (!found && req.result) { found = req.result; } };
                });
                tx.oncomplete = function () { db.close(); resolve(found); };
                tx.onerror = function () { db.close(); resolve(found); };
            });
        }).then(function (rec) {
            if (!rec) { hideLoading(); return; }
            /* 旧版本 cacheCurrentBook 用 document.title 存书名，标题伪装期间会把
               “百度一下，你就知道”写进 title；这里读取时兜底，避免显示伪装标题。 */
            var rawTitle = String(rec.title || '');
            var fake = /百度一下|百度一下[,，]你就知道/.test(rawTitle);
            /* 生成页内嵌书单 __BR_OFFLINE_BOOKS__ 的 title 是静态写入的，不受
               document.title 伪装污染；被污染的 IndexedDB 记录用这里的值纠正。 */
            var cleanTitle = '';
            try {
                var embedded = (window.__BR_OFFLINE_BOOKS__ || []).filter(function (x) {
                    return String(x.book_key || x.book_id) === String(id);
                })[0];
                if (embedded && embedded.title && !/百度一下/.test(String(embedded.title))) {
                    cleanTitle = String(embedded.title);
                }
            } catch (e) {}
            var bookTitle = (fake || !rawTitle)
                ? (cleanTitle || b.title || rec.book_id || rec.book_key || id || '书籍')
                : rawTitle;
            $('offlineTitle').textContent = bookTitle;
            $('offlineBody').innerHTML = rec.html || '';
            applyReaderSettings();
            $('offlineReader').classList.add('open');
            $('offlineReader').scrollTop = 0;
            $('portalRoot').style.display = 'none';
            /* 本地书面板是全屏层，portal 的全局滚动按钮(z-index 8000)会盖在其上。
               工具栏已提供「顶部/底部」，这里隐藏全局按钮避免孤立悬浮。 */
            var scrollNav = document.querySelector('.br-scroll-nav');
            if (scrollNav) { scrollNav.style.display = 'none'; }
            hideLoading();
        }).catch(function () { hideLoading(); });
    }

    function applyReaderSettings() {
        var s = safe(function () { return JSON.parse(localStorage.getItem('readerSettings') || '{}'); }) || {};
        var body = $('offlineBody');
        if (s.font_size) { body.style.fontSize = s.font_size + 'px'; }
        if (s.line_height) { body.style.lineHeight = s.line_height; }
        if (s.font_family) { body.style.fontFamily = s.font_family; }
    }

    /* 书库卡片：把书导出为 TXT 下载到本机/手机，脱离局域网后也能继续看 */
    function downloadBookTxt(book, title) {
        book = book || {};
        var bookKey = book.book_key || '';
        if (!bookKey) { alert(L.download_failed); return; }
        window.BRDataSource.http.downloadBook(bookKey)
            .then(function (res) {
                var a = document.createElement('a');
                var url = URL.createObjectURL(res.blob);
                var marker = "filename*=UTF-8''";
                var i = res.cd.indexOf(marker);
                var name = '';
                if (i >= 0) {
                    try { name = decodeURIComponent(res.cd.slice(i + marker.length).split(';')[0].trim()); } catch (e) {}
                }
                a.href = url;
                a.download = name || (String(title || 'book').replace(/[:*?"<>|]/g, '_') + '.txt');
                document.body.appendChild(a);
                a.click();
                document.body.removeChild(a);
                setTimeout(function () { URL.revokeObjectURL(url); }, 2000);
            })
            .catch(function (e) { alert(L.download_failed + ': ' + e.message); });
    }

    /* 书名决定封面配色：同一本书在任何设备上颜色一致 */
    function coverTone(text) {
        var sum = 0;
        for (var i = 0; i < text.length; i++) { sum = (sum * 31 + text.charCodeAt(i)) % 1000003; }
        return sum % 6;
    }
    function makeCard(b) {
        var card = document.createElement('div');
        card.className = 'book-card';
        if (b.book_key) { card.setAttribute('data-book-key', b.book_key); }
        var title = String(b.title || b.novel_title || b.name || L.portal_title);

        /* 管理模式下的选择复选框（仅本地书籍 tab 可见，CSS 控制显隐） */
        var check = document.createElement('label');
        check.className = 'br-card-check';
        var checkBox = document.createElement('input');
        checkBox.type = 'checkbox';
        checkBox.className = 'br-card-checkbox';
        checkBox.checked = !!selectedBooks[b.book_key];
        checkBox.addEventListener('change', function () {
            if (checkBox.checked) { selectedBooks[b.book_key] = true; }
            else { delete selectedBooks[b.book_key]; }
            card.classList.toggle('selected', checkBox.checked);
        });
        check.appendChild(checkBox);

        var cover = document.createElement('div');
        cover.className = 'book-cover book-cover--' + coverTone(title);
        cover.setAttribute('aria-hidden', 'true');
        cover.textContent = (title.trim().charAt(0) || '书').toUpperCase();

        var meta = document.createElement('div');
        meta.className = 'book-meta';
        var h = document.createElement('h3');
        h.textContent = title;
        h.title = title;
        var author = document.createElement('p');
        author.className = 'book-author';
        var authorText = String(b.author || '').trim();
        author.textContent = authorText || (mode === 'local' ? L.portal_local_books : '—');
        if (!(mode === 'local' && !authorText)) {
            var authorUnknown = !authorText || window.BRPortalIsUnknownAuthor(authorText);
            var linkAuthor = authorUnknown ? '未知作者' : authorText;
            author.classList.add('br-author-link');
            author.title = L.portal_author_tip || '点击筛选该作者全部书籍';
            author.tabIndex = 0;
            author.addEventListener('click', function (e) {
                e.stopPropagation();
                if (window.BRPortalFilterAuthor) { window.BRPortalFilterAuthor(linkAuthor); }
            });
            author.addEventListener('keydown', function (e) {
                if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault(); e.stopPropagation();
                    if (window.BRPortalFilterAuthor) { window.BRPortalFilterAuthor(linkAuthor); }
                }
            });
        }
        meta.appendChild(h);
        meta.appendChild(author);

        var categories = document.createElement('p');
        categories.className = 'book-categories';
        var categoriesFull = String(b.categories || '').split(',').map(function (x) { return x.trim(); }).filter(Boolean).join(' | ');
        categories.textContent = categoriesFull;
        categories.title = categoriesFull;
        if (categoriesFull) { meta.appendChild(categories); }

        /* P6.16：书库卡片显示「上次在 X 读到 Y%」，进度由后端书单摘要下发 */
        var pct = Math.round(Number(b.reading_progress || 0) * 100);
        if (pct > 0) {
            var lastRead = document.createElement('p');
            lastRead.className = 'book-last-read';
            var device = String(b.device_name || '').trim() || L.portal_unknown_device || '其他设备';
            lastRead.textContent = (L.portal_last_read || '上次在 %s 读到 %d%%')
                .replace('%s', device).replace('%d%%', pct + '%');
            lastRead.title = String(b.updated_at || '');
            meta.appendChild(lastRead);
        }

        var chips = document.createElement('div');
        chips.className = 'book-chips';
        [b.format, b.status].forEach(function (text) {
            if (!text) { return; }
            var chip = document.createElement('span');
            chip.className = 'book-chip';
            chip.textContent = text;
            chips.appendChild(chip);
        });
        if (mode === 'local') {
            var offlineChip = document.createElement('span');
            offlineChip.className = 'book-chip book-chip--offline';
            offlineChip.textContent = L.offline;
            chips.appendChild(offlineChip);
        }
        meta.appendChild(chips);

        var arrow = document.createElement('span');
        arrow.className = 'book-arrow';
        arrow.setAttribute('aria-hidden', 'true');
        arrow.textContent = '›';

        if (mode === 'network' && b.book_key) {
            var download = document.createElement('button');
            download.type = 'button';
            download.className = 'book-download';
            download.title = L.download_txt;
            download.textContent = L.download_txt || 'TXT';
            download.addEventListener('click', function (e) {
                e.stopPropagation();
                downloadBookTxt(b, title);
            });
            chips.appendChild(download);
        }
        if (mode === 'local' && b._blob) {
            var syncBtn = document.createElement('button');
            syncBtn.type = 'button';
            syncBtn.className = 'book-download';
            syncBtn.title = L.sync_to_backend;
            syncBtn.textContent = b.status ? L.synced : (L.sync_to_backend || '同步');
            syncBtn.disabled = !!b.status;
            syncBtn.addEventListener('click', function (e) {
                e.stopPropagation();
                syncBookToBackend(b, title, syncBtn);
            });
            chips.appendChild(syncBtn);
        }

        card.appendChild(check);
        card.appendChild(cover);
        card.appendChild(meta);
        card.appendChild(arrow);
        if (manageMode && selectedBooks[b.book_key]) { card.classList.add('selected'); }
        card.addEventListener('click', function (e) {
            /* 管理模式：点卡片切换选中，不打开书 */
            if (manageMode) {
                if (e && e.target && e.target.tagName === 'INPUT') { return; }
                checkBox.checked = !checkBox.checked;
                checkBox.dispatchEvent(new Event('change'));
                return;
            }
            var ref = b.reader_url || '';
            showLoading(b.title || b.novel_title || b.name || '');
            recordReadingHistory(b);
            if (ref.indexOf('indexeddb:') === 0) {
                /* indexeddb: 有三种书，必须区分，否则会误走后端 iframe 报
                   「文件不存在或不在书库中」：
                   ① 服务端缓存书（_hasPath=true 且 key 为 20 位十六进制）：后端有它，
                      /reader?book=<key> 能动态生成完整阅读器，在线时优先走 iframe 完整菜单。
                   ② 旧缓存缺 __BR_BOOK_KEY__ 的书：key 退化成书名、path 可能非空，
                      后端无法按书名找书，只能用 #offlineReader 读 IndexedDB 正文。
                   ③ 纯浏览器上传书（_hasPath=false，正文只在 IndexedDB、后端没有）：
                      只能用 #offlineReader 简化面板，绝不能走后端 iframe。 */
                if (!b._hasPath || !isBackendBookKey(b.book_key)) { openOfflineBook(b.book_key, b); return; }
                var openFull = function () {
                    if (b.book_key && window.BRAppRouter) {
                        openWithFrame(function () { window.BRAppRouter.showReader(b.book_key, '', true, b.title || b.novel_title || b.name || ''); });
                    } else {
                        openOfflineBook(b.book_key, b);
                    }
                };
                var online = null;
                try { online = checkNet(); } catch (e) {}
                if (online && typeof online.then === 'function') {
                    online.then(function (ok) { if (ok) { openFull(); } else { openOfflineBook(b.book_key, b); } })
                           .catch(function () { openOfflineBook(b.book_key, b); });
                } else {
                    openOfflineBook(b.book_key, b);
                }
                return;
            }
            if (!window.BRAppRouter) {
                if (ref && ref.indexOf('file:') === 0) { location.href = ref; return; }
                if (b.book_key) { location.href = window.BRAppRuntime.readerUrl(b.book_key); return; }
                hideLoading(); return;
            }
            if (ref && ref.indexOf('file:') === 0) {
                openWithFrame(function () { window.BRAppRouter.showReader(b.book_key, ref, true, b.title || b.novel_title || b.name || ''); });
                return;
            }
            if (!b.book_key) { hideLoading(); return; }
            openWithFrame(function () { window.BRAppRouter.showReader(b.book_key, '', true, b.title || b.novel_title || b.name || ''); });
        });
        return card;
    }

    function pageWindow(current, pages) {
        /* 手机宽度放不下 7 个页码 + 两个箭头，会被 flex-wrap 挤成两行，
           因此窄屏用更紧凑的窗口，保证「上一页 / 页码 / 下一页」同一行。 */
        var compact = window.innerWidth <= 768;
        var maxNumbers = compact ? 5 : 7;
        var span = compact ? 0 : 1;
        var out = [], i;
        if (pages <= maxNumbers) { for (i = 1; i <= pages; i++) { out.push(i); } return out; }
        out.push(1);
        var start = Math.max(2, Math.min(pages - 1, current - span));
        var end = Math.min(pages - 1, Math.max(start, current + span));
        if (start > 2) { out.push('…'); }
        for (i = start; i <= end; i++) { out.push(i); }
        if (end < pages - 1) { out.push('…'); }
        out.push(pages);
        return out;
    }
    var PAGERS = [
        { root: 'pagerTop', prev: 'prevPageTop', next: 'nextPageTop', nums: 'pageNumbersTop', info: 'pageInfoTop', jump: 'jumpPageTop', go: 'jumpGoTop' },
        { root: 'pager', prev: 'prevPage', next: 'nextPage', nums: 'pageNumbers', info: 'pageInfo', jump: 'jumpPage', go: 'jumpGo' }
    ];
    function jumpToPage(p) {
        var input = $(p.jump);
        if (!input) { return; }
        var pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
        var raw = String(input.value || '').trim();
        var n = /^\d+$/.test(raw) ? parseInt(raw, 10) : NaN;
        if (!isFinite(n) || n < 1 || n > pages) {
            setTip((L.portal_jump_invalid || '请输入 1–%d 之间的页码').replace('%d', pages));
            input.value = '';
            input.focus();
            return;
        }
        input.value = '';
        goPage(n);
    }
    function renderPager(pages) {
        var visible = total > PAGE_SIZE;
        var win = pageWindow(page, pages);
        PAGERS.forEach(function (p) {
            var pager = $(p.root);
            if (!pager) { return; }
            pager.style.display = visible ? 'flex' : 'none';
            var prev = $(p.prev), next = $(p.next);
            if (prev) { prev.disabled = page <= 1; }
            if (next) { next.disabled = page >= pages; }
            var info = $(p.info);
            if (info) {
                info.textContent = (L.portal_page || '%d / %d').replace('%d', page).replace('%d', pages);
            }
            var jump = $(p.jump);
            if (jump) { jump.max = pages; jump.placeholder = page; }
            var nums = $(p.nums);
            if (!nums) { return; }
            nums.innerHTML = '';
            win.forEach(function (n) {
                if (n === '…') {
                    var dots = document.createElement('span');
                    dots.className = 'br-pager-ellipsis';
                    dots.textContent = '…';
                    nums.appendChild(dots);
                    return;
                }
                var btn = document.createElement('button');
                btn.type = 'button';
                btn.className = 'br-pager-num' + (n === page ? ' active' : '');
                btn.textContent = n;
                btn.addEventListener('click', function () { goPage(n); });
                nums.appendChild(btn);
            });
        });
    }
    function goPage(n) {
        page = Math.max(1, n);
        loadBooks();
        safe(function () { window.scrollTo(0, 0); });
    }
    function render(items, totalArg) {
        var grid = $('bookGrid'), empty = $('empty');
        if (!grid) { return; }
        items = items || [];
        total = (typeof totalArg === 'number') ? totalArg : items.length;
        var pages = Math.max(1, Math.ceil(total / PAGE_SIZE));
        if (page > pages) { page = pages; }
        grid.innerHTML = '';
        items.forEach(function (b) { grid.appendChild(makeCard(b)); });

        var count = $('bookCount');
        if (count) {
            var fmt = keyword ? (L.portal_found || '%d') : (L.portal_count || '%d');
            count.textContent = fmt.replace('%d', total);
        }
        if (empty) {
            empty.style.display = items.length ? 'none' : 'flex';
            empty.innerHTML = '';
            var icon = document.createElement('span');
            icon.className = 'br-portal-empty-icon';
            icon.textContent = '书';
            var text = document.createElement('span');
            text.className = 'br-portal-empty-text';
            text.textContent = keyword ? L.portal_no_match
                : (mode === 'offline' ? L.portal_no_offline : L.portal_empty);
            empty.appendChild(icon);
            empty.appendChild(text);
        }
        renderPager(pages);
        if (window.BRPortalMgmt) { window.BRPortalMgmt.afterRender(items); }
    }

    function syncNav() {
        var current = mode === 'local' ? 'offline' : 'library';
        Array.prototype.forEach.call($('brMobileNav').querySelectorAll('button[data-nav]'), function (btn) {
            btn.classList.toggle('active', btn.getAttribute('data-nav') === current);
        });
    }

    /* ---------- 本地书籍管理：清理选中 / 全部清除 ---------- */
    function setManageMode(on) {
        manageMode = !!on;
        if (!manageMode) { selectedBooks = Object.create(null); }
        var portal = document.querySelector('.br-portal');
        var tabs = document.querySelector('.br-portal-tabs');
        var bar = $('localManageBar');
        if (portal) { portal.classList.toggle('manage-mode', manageMode); }
        if (tabs) { tabs.classList.toggle('manage-visible', mode === 'local' || mode === 'history'); }
        if (bar) { bar.style.display = manageMode ? 'flex' : 'none'; }
        loadBooks(1);
    }
    function deleteLocalBooks(keys, all) {
        var list = all ? null : Object.keys(keys || {}).filter(function (k) { return !!k; });
        if (!all && (!list || !list.length)) { setTip(L.portal_select_first || '请先选择书籍'); return; }
        var msg = all ? (L.portal_confirm_delete_all || '确定清除全部本地书籍？此操作不可恢复。')
                      : (L.portal_confirm_delete_selected || '确定删除选中的书籍？');
        if (!window.confirm(msg)) { return; }
        /* 撤销快照只在内存保存本次会话：IndexedDB 里的 Blob 不能序列化到 localStorage。
           必须取原始记录（含 id 主键），不能用 collectLocalBooks() 的展示用精简对象。*/
        var snapshot = [];
        /* 主删除只操作 books store：book_index 在部分旧库并未创建，
           若与 books 放进同一 readwrite 事务，NotFoundError 会让整笔删除回滚。 */
        return window.BRDataSource.local.listBooks().then(function (records) {
            snapshot = (records || []).filter(function (r) {
                return all || list.indexOf(String(r.book_key || r.id || '')) >= 0;
            });
            return window.BRDataSource.local.openDB();
        }).then(function (db) {
            return new Promise(function (resolve) {
                var tx = db.transaction(STORE, 'readwrite');
                var store = tx.objectStore(STORE);
                if (all) { store.clear(); }
                else { list.forEach(function (k) { store.delete(k); }); }
                tx.oncomplete = function () { resolve(true); };
                tx.onerror = function () { resolve(false); };
                tx.onabort = function () { resolve(false); };
            }).then(function (ok) { db.close(); return ok; });
        }).then(function (ok) {
            /* 删除改了 books store，失效 listBooks 缓存，避免切回本地 tab 显示已删书。 */
            window.BRDataSource.local.invalidateBooks();
            /* 网络书单索引是可选缓存：存在才清理，失败也不影响本地书删除结果。 */
            pruneLocalIndex(all, list);
            selectedBooks = Object.create(null);
            setManageMode(false);
            if (ok) {
                undoTrash = { books: snapshot, at: Date.now() };
            }
            setTip(ok ? ((L.portal_cleared || '已清除') + (L.portal_undo_hint || '（可点“撤销删除”恢复）'))
                      : (L.upload_failed || '操作失败'));
        }).catch(function () { setTip(L.upload_failed || '操作失败'); });
    }
    function deleteHistoryBooks(keys, all) {
        var list = all ? null : Object.keys(keys || {}).filter(function (k) { return !!k; });
        if (!all && (!list || !list.length)) { setTip(L.portal_select_first || '请先选择书籍'); return; }
        var msg = all ? (L.portal_confirm_clear_history || '确定清除全部阅读历史？此操作不可恢复。')
                      : (L.portal_confirm_delete_history || '确定删除选中的阅读历史？');
        if (!window.confirm(msg)) { return; }
        var ds = window.BRDataSource.local;
        /* all=true 不依赖任何勾选，直接清空整份历史。 */
        var ok = all ? ds.clearHistory() : ds.deleteHistory(keys);
        selectedBooks = Object.create(null);
        setManageMode(false);
        setTip(ok ? (L.portal_cleared || '已清除') : (L.upload_failed || '操作失败'));
    }
    function pruneLocalIndex(all, list) {
        return openDB().then(function (db) {
            return new Promise(function (resolve) {
                if (!db.objectStoreNames.contains(INDEX_STORE)) { db.close(); resolve(); return; }
                var tx = db.transaction(INDEX_STORE, 'readwrite');
                var idx = tx.objectStore(INDEX_STORE);
                var g = idx.get('all');
                g.onsuccess = function () {
                    var data = g.result;
                    if (data && Array.isArray(data.items)) {
                        data.items = data.items.filter(function (it) {
                            if (all) { return false; }
                            var k = String(it.book_key || it.id || '');
                            return list.indexOf(k) < 0;
                        });
                        idx.put(data);
                    }
                };
                tx.oncomplete = function () { db.close(); resolve(); };
                tx.onerror = function () { db.close(); resolve(); };
                tx.onabort = function () { db.close(); resolve(); };
            });
        }).catch(function () {});
    }

    function setMode(m) {
        mode = m;
        page = 1;
        if (manageMode && m !== 'local' && m !== 'history') { setManageMode(false); }
        ['tabHistory', 'tabLocal', 'tabNetwork'].forEach(function (id) {
            var el = $(id);
            if (el) { el.classList.toggle('active', id === 'tab' + m.charAt(0).toUpperCase() + m.slice(1)); }
        });
        var tabs = document.querySelector('.br-portal-tabs');
        if (tabs) { tabs.classList.toggle('manage-visible', mode === 'local' || mode === 'history'); }
        syncNav();
        loadBooks(1);
    }

    /* 书库自动刷新：间隔只存 localStorage，网络版/离线版共用；修改后立即重新计时 */
    function getRefreshMinutes() {
        var v = parseInt(safe(function () { return localStorage.getItem(REFRESH_KEY); }) || '', 10);
        return (isFinite(v) && v >= 1) ? v : REFRESH_DEFAULT;
    }
    function restartAutoRefresh() {
        if (autoRefreshTimer) { clearInterval(autoRefreshTimer); autoRefreshTimer = null; }
        var minutes = getRefreshMinutes();
        /* 非书库视图（如阅读页）不刷新列表，避免无谓的数据请求 */
        autoRefreshTimer = setInterval(function () {
            /* 只在书库视图刷新；阅读页或设置页时不打断用户 */
            var view = safe(function () { return window.BRAppRouter && window.BRAppRouter.current(); });
            if (view && view !== 'library') { return; }
            loadBooks(page);
        }, minutes * 60 * 1000);
    }
    function openSettings() {
        $('brSettingsView').classList.add('open');
        document.documentElement.classList.add('br-settings-open');
        $('backendInput').value = backend();
        $('keyInput').value = key();
        var s = safe(function () { return JSON.parse(localStorage.getItem('readerSettings') || '{}'); }) || {};
        $('fontSizeInput').value = parseInt(s.font_size || 18, 10);
        $('fontSizeValue').textContent = $('fontSizeInput').value;
        $('lineHeightInput').value = Math.round(parseFloat(s.line_height || 1.8) * 10);
        $('lineHeightValue').textContent = parseFloat(s.line_height || 1.8).toFixed(1);
        $('darkInput').checked = document.documentElement.classList.contains('br-dark');
        if ($('refreshIntervalInput')) { $('refreshIntervalInput').value = getRefreshMinutes(); }
        location.hash = 'settings';
        checkNet();
    }
    function closeSettings() {
        $('brSettingsView').classList.remove('open');
        document.documentElement.classList.remove('br-settings-open');
        syncNav();
        if (location.hash === '#settings') { history.replaceState(null, '', location.pathname + '#library'); }
    }
    function saveSettings() {
        var s = safe(function () { return JSON.parse(localStorage.getItem('readerSettings') || '{}'); }) || {};
        s.font_size = $('fontSizeInput').value;
        s.line_height = (parseInt($('lineHeightInput').value, 10) / 10).toFixed(1);
        safe(function () { localStorage.setItem('readerSettings', JSON.stringify(s)); });
        document.documentElement.classList.toggle('br-dark', $('darkInput').checked);
        /* 离线阅读页若已打开，拖动滑块即时生效，不必退出后重新打开书籍 */
        applyReaderSettings();
    }

    /* ---------- 上传书籍：网络版写入服务端书库，离线版写入 IndexedDB ---------- */
    function randomBookKey() {
        var bytes = new Uint8Array(10);
        if (window.crypto && window.crypto.getRandomValues) { window.crypto.getRandomValues(bytes); }
        else { for (var i = 0; i < bytes.length; i++) { bytes[i] = Math.floor(Math.random() * 256); } }
        return Array.prototype.map.call(bytes, function (b) { return ('0' + b.toString(16)).slice(-2); }).join('');
    }
    function escapeHtml(text) {
        return String(text == null ? '' : text)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }
    function saveLocalBook(record) {
        return window.BRDataSource.local.saveBook(record);
    }
    function postBookBlob(blob, fileName, bookTitle) {
        return window.BRDataSource.http.uploadBook(blob, fileName, bookTitle)
            .then(function (d) {
                if (!d || !d.success) { throw new Error((d && d.error) || 'http'); }
                return d.book;
            });
    }
    /* 上传先入 IndexedDB：无论网络版还是离线版，书籍默认只在浏览器里。
       网络版可在本地书籍里点「同步到后端」单独上传到 Python 书架。 */
    function uploadToLocal(file) {
        return new Promise(function (resolve, reject) {
            var ext = (file.name.split('.').pop() || '').toLowerCase();
            var isText = (ext === 'txt' || ext === 'md');
            var reader = new FileReader();
            reader.onerror = function () { reject(new Error(L.upload_failed)); };
            reader.onload = function () {
                var k = randomBookKey();
                var title = file.name.replace(/\.[^.]+$/, '');
                var categories = classifyCategoriesLocally(title, '', isText ? String(reader.result || '') : '');
                var html = isText
                    ? '<h2>' + escapeHtml(title) + '</h2><pre style="white-space:pre-wrap;font:inherit">' +
                      escapeHtml(String(reader.result || '')) + '</pre>'
                    : '<h2>' + escapeHtml(title) + '</h2><p>' + escapeHtml(L.binary_local_hint || '该格式暂不支持浏览器内直接阅读，请先同步到后端。') + '</p>';
                saveLocalBook({
                    id: k, book_key: k, title: title, html: html,
                    path: '', format: ext.toUpperCase(), file_name: file.name,
                    categories: categories, blob: file, synced: false, savedAt: Date.now()
                }).then(function (ok) {
                    if (!ok) { reject(new Error(L.upload_failed)); return; }
                    OFFLINE_BOOKS.push({
                        book_key: k, book_id: k, title: title, author: '',
                        format: ext.toUpperCase(), tags: '', pinyin: '', categories: categories,
                        reader_url: 'indexeddb:' + k, savedAt: Date.now()
                    });
                    resolve(true);
                });
            };
            if (ext === 'txt' || ext === 'md') { reader.readAsText(file); }
            else { reader.readAsArrayBuffer(file); }
        });
    }
    function syncBookToBackend(b, title, btn) {
        var blob = b._blob || (b._record && b._record.blob);
        if (!blob) { alert(L.upload_failed + ': 原始文件不可用'); return; }
        if (btn) { btn.disabled = true; }
        setTip(L.sync_to_backend + '…');
        var fileName = (b._record && b._record.file_name) || (title || 'book') + '.' + (b.format || 'txt').toLowerCase();
        /* 先读完整记录再合并：book 列表对象只带 _blob、不带 html/blob/title 等原始字段。
           旧实现用 b._record || {} 合并，同步后只剩 id/book_key/synced，把 html 抹掉，
           导致本地书再次打开时内容页空白。这里以 IndexedDB 里的完整记录为准。 */
        window.BRDataSource.local.getBook(b.book_key).then(function (full) {
            return postBookBlob(blob, fileName, title || b.title).then(function () {
                var base = full || b._record || {};
                return saveLocalBook(Object.assign({}, base, {
                    id: b.book_key, book_key: b.book_key,
                    title: base.title || title || b.title,
                    blob: base.blob || blob,
                    html: base.html || '',
                    synced: true
                }));
            });
        }).then(function () {
            setMode('local');
            setTimeout(function () { setTip(L.synced); }, 80);
        }).catch(function (e) {
            var msg = L.upload_failed + ': ' + (e.message || e);
            setTip(msg);
            alert(msg);
            if (btn) { btn.disabled = false; }
        });
    }
    function uploadFiles(files) {
        if (!files || !files.length) { return; }
        var jobs = [];
        var uploadBtn = $('uploadBtn');
        if (uploadBtn) { uploadBtn.disabled = true; }
        setTip(L.portal_upload + '…');
        Array.prototype.forEach.call(files, function (f) {
            jobs.push(uploadToLocal(f).catch(function (e) {
                alert(L.upload_failed + ': ' + (e.message || e));
                return null;
            }));
        });
        Promise.all(jobs).then(function (results) {
            var ok = (results || []).filter(function (r) { return r; }).length;
            setMode('local');
            setTimeout(function () { setTip(L.upload_ok + ' ' + ok + '/' + files.length); }, 80);
        }).finally(function () {
            if (uploadBtn) { uploadBtn.disabled = false; }
        });
    }

    /* P6.17：书库页笔记/标注导出导入。JSON 可再导入，Markdown 供阅读；
       后端按 id 去重合并，重复导入不会新增条目。 */
    function notesUrl(path, params) {
        return withKey(backend() + path + (params || ''));
    }
    function downloadNotes(text, name, type) {
        var blob = new Blob([text], { type: type });
        var a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = name;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        setTimeout(function () { URL.revokeObjectURL(a.href); }, 2000);
    }
    function notesFailed(e) {
        setTip((L.portal_notes_failed || '笔记操作失败') + ': ' + (e && e.message ? e.message : e));
    }
    function exportNotes(format) {
        var md = format === 'markdown';
        fetch(notesUrl('/api/portal/annotations/export', '?format=' + encodeURIComponent(format)),
              { headers: headers() })
            .then(function (r) { if (!r.ok) { throw new Error('HTTP ' + r.status); } return r.text(); })
            .then(function (text) {
                downloadNotes(text, md ? 'newreader_notes.md' : 'newreader_notes.json',
                              md ? 'text/markdown' : 'application/json');
            })
            .catch(notesFailed);
    }
    function importNotesFile(file) {
        var reader = new FileReader();
        reader.onload = function () {
            var payload;
            try {
                payload = JSON.parse(reader.result);
                if (!payload || !Array.isArray(payload.books)) { throw new Error('bad format'); }
            } catch (e) { notesFailed(e); return; }
            fetch(notesUrl('/api/portal/annotations/import'),
                  { method: 'POST', headers: headers(), body: JSON.stringify(payload) })
                .then(function (r) { if (!r.ok) { throw new Error('HTTP ' + r.status); } return r.json(); })
                .then(function (res) {
                    if (!res || !res.success) { throw new Error((res && res.error) || 'failed'); }
                    setTip((L.portal_notes_imported || '导入完成，新增') + ' ' + res.added +
                           '（重复 ' + res.duplicates + '）');
                })
                .catch(notesFailed);
        };
        reader.readAsText(file);
    }

    /* ---------- 数据流转：书库备份 / 恢复 + 本地删除撤销（仅本次会话） ---------- */
    var undoTrash = null;

    function exportLibraryBackup() {
        statsSource().then(function (list) {
            var hist = safe(function () { return window.BRDataSource.local.history() || []; }) || [];
            var payload = {
                type: 'newreader-library-backup', version: 1,
                exported_at: new Date().toISOString(),
                books: (list || []).map(function (b) {
                    return {
                        book_key: b.book_key || b.id || '',
                        title: b.title || b.novel_title || b.name || '',
                        author: b.author || '', categories: b.categories || '', tags: b.tags || '',
                        format: b.format || '', file_size: Number(b.file_size || 0),
                        reading_progress: Number(b.reading_progress || 0),
                        updated_at: b.updated_at || '', device_name: b.device_name || ''
                    };
                }),
                organize: { filter: portalFilter, sort: portalSort, group: portalGroup, smartLists: smartLists },
                history: hist
            };
            downloadNotes(JSON.stringify(payload, null, 2), 'newreader_library_backup.json', 'application/json');
            setTip((L.portal_backup_exported || '已导出备份') + '：' + payload.books.length);
        }).catch(function () { setTip(L.portal_backup_failed || '备份失败'); });
    }

    function importLibraryBackup(file) {
        return new Promise(function (resolve) {
            var reader = new FileReader();
            reader.onload = function () {
                var data;
                try { data = JSON.parse(reader.result); } catch (e) { setTip(L.portal_backup_invalid || '备份文件无效'); resolve(false); return; }
                if (!data || data.type !== 'newreader-library-backup') {
                    setTip(L.portal_backup_invalid || '备份文件无效');
                    resolve(false);
                    return;
                }
                var org = data.organize || {};
                if (org.filter) { portalFilter = org.filter; writeStore(FILTER_STORE, portalFilter); }
                if (SORT_KEYS.indexOf(org.sort) >= 0) { portalSort = org.sort; writeStore(SORT_STORE, portalSort); }
                if (GROUP_KEYS.indexOf(org.group) >= 0) { portalGroup = org.group; writeStore(GROUP_STORE, portalGroup); }
                clearHeaderSort();
                setAuthorFilter('', false);
                if (Object.prototype.toString.call(org.smartLists) === '[object Array]') {
                    smartLists = org.smartLists;
                    writeStore(SMART_STORE, smartLists);
                }
                var added = 0;
                if (Object.prototype.toString.call(data.history) === '[object Array]') {
                    var ds = window.BRDataSource.local;
                    var current = safe(function () { return ds.history() || []; }) || [];
                    var seen = {};
                    current.forEach(function (h) { seen[String(h.bookId || h.id || '')] = 1; });
                    data.history.forEach(function (h) {
                        var key = String(h.bookId || h.id || '');
                        if (!key || seen[key]) { return; }
                        current.push(h); seen[key] = 1; added++;
                    });
                    ds.saveHistory(current.slice(0, 50));
                }
                applyOrganizeControls();
                loadBooks(1);
                setTip((L.portal_backup_imported || '已恢复备份') + '：' + added);
                resolve(true);
            };
            reader.onerror = function () { setTip(L.portal_backup_invalid || '备份文件无效'); resolve(false); };
            reader.readAsText(file);
        });
    }

    function undoLocalDelete() {
        if (!undoTrash) { setTip(L.portal_undo_none || '没有可撤销的删除'); return; }
        var books = undoTrash.books;
        window.BRDataSource.local.openDB().then(function (db) {
            return new Promise(function (resolve) {
                var tx = db.transaction(STORE, 'readwrite');
                var store = tx.objectStore(STORE);
                books.forEach(function (b) { store.put(b); });
                tx.oncomplete = function () { resolve(true); };
                tx.onerror = function () { resolve(false); };
                tx.onabort = function () { resolve(false); };
            }).then(function (ok) { db.close(); return ok; });
        }).then(function (ok) {
            /* 撤销删除把记录写回 books store，失效缓存后 loadBooks 才能看到恢复的书。 */
            window.BRDataSource.local.invalidateBooks();
            undoTrash = null;
            setTip(ok ? (L.portal_undo_done || '已撤销删除') : (L.upload_failed || '恢复失败'));
            loadBooks(1);
        }).catch(function () { setTip(L.upload_failed || '恢复失败'); });
    }

    /* ---------- 统计与健康：全量公开索引在浏览器端算数，不下发路径 ---------- */
    function statsSource() {
        if (mode === 'local') { return collectLocalBooks(); }
        if (mode === 'history') { return Promise.resolve([]); }
        return window.BRDataSource.http.bookIndex().then(function (d) {
            if (typeof d === 'string') { d = safe(function () { return JSON.parse(d); }) || {}; }
            return pickItems(d);
        });
    }

    function normalizeTitleForStats(title) {
        return String(title || '').toLowerCase()
            .replace(/[\s，。！？、；：""''（）《》\-_.,!?;:'"()\[\]]+/g, '');
    }

    function computeLibraryStats(list) {
        var cats = {}, authors = {}, byTitle = {}, missing = [], size = 0, progressing = 0;
        (list || []).forEach(function (b) {
            var cat = String(b.categories || '').split(',')[0].trim();
            if (cat) { cats[cat] = 1; }
            var author = String(b.author || '').trim();
            if (author) { authors[author] = 1; }
            var key = normalizeTitleForStats(b.title || b.novel_title || b.name);
            if (key) { (byTitle[key] = byTitle[key] || []).push(b); }
            var noFile = mode === 'local' ? b._hasPath === false : Number(b.file_size || 0) <= 0;
            if (noFile) { missing.push(b); }
            size += Number(b.file_size || 0);
            if (Number(b.reading_progress || 0) > 0) { progressing++; }
        });
        var duplicates = Object.keys(byTitle).map(function (key) {
            return byTitle[key];
        }).filter(function (group) { return group.length > 1; });
        return {
            total: (list || []).length,
            categories: Object.keys(cats).length,
            authors: Object.keys(authors).length,
            sizeMB: (size / 1048576).toFixed(1),
            progressing: progressing,
            missing: missing,
            duplicates: duplicates
        };
    }

    /* ---------- 疑似重复人工排查：分组 + 元数据 + 预览 + 入回收站批量删除 ---------- */
    var lastLibraryStats = null;
    var dupGroups = [];
    var dupActiveGroup = 0;
    var dupSelected = {};  // book_key -> book
    var dupExcerpts = {};  // book_key -> 200字正文摘要

    function dupFmtSize(n) {
        var bytes = Number(n || 0);
        if (bytes < 1024) { return (bytes || 0) + ' B'; }
        if (bytes < 1048576) { return (bytes / 1024).toFixed(1) + ' KB'; }
        return (bytes / 1048576).toFixed(2) + ' MB';
    }
    function dupFmtDate(s) {
        return s ? String(s).slice(0, 16).replace('T', ' ') : '—';
    }
    function dupBookTitle(b) {
        return String(b.title || b.novel_title || b.name || '未命名');
    }
    function dupGroupTitle(g) {
        return g && g.length ? dupBookTitle(g[0]) : '';
    }
    function dupGroupSize(g) {
        return (g || []).reduce(function (sum, b) { return sum + Number(b.file_size || 0); }, 0);
    }
    function dupSelectedInGroup(g) {
        return (g || []).filter(function (b) { return !!dupSelected[b.book_key]; }).length;
    }
    function dupSortGroup(g) {
        return (g || []).slice().sort(function (a, b) {
            return Number(b.file_size || 0) - Number(a.file_size || 0);
        });
    }
    function renderDupSummary() {
        var sum = $('dupReviewSummary'), del = $('dupDeleteSelected');
        var n = Object.keys(dupSelected).length;
        if (sum) { sum.innerHTML = (L.portal_dup_groups || '分组') + ' ' + dupGroups.length + ' · ' +
            '<span class="br-dup-selected-count">' + (L.portal_dup_selected || '已选') +
            '<strong>' + n + '</strong></span>'; }
        if (del) { del.disabled = n === 0 || mode === 'local'; }
    }
    function renderDupGroups() {
        var box = $('dupGroups');
        if (!box) { return; }
        if (!dupGroups.length) {
            box.innerHTML = '<div class="br-dup-empty">' + (L.portal_stats_none || '未发现异常') + '</div>';
            return;
        }
        box.innerHTML = dupGroups.map(function (g, i) {
            var sel = dupSelectedInGroup(g);
            return '<button type="button" class="br-dup-group' + (i === dupActiveGroup ? ' active' : '') +
                '" data-dup-group="' + i + '"><span class="br-dup-group-index">' + (i + 1) +
                '.</span>' + escapeHtml(dupGroupTitle(g)) +
                '<small>' + g.length + ' 本 · ' + dupFmtSize(dupGroupSize(g)) + '</small>' +
                (sel ? '<span class="br-dup-selected-count">' + (L.portal_dup_selected || '已选') +
                    '<strong>' + sel + '</strong></span>' : '') + '</button>';
        }).join('');
    }
    function loadDupExcerpts(group) {
        if (!group || mode === 'local') { return; }
        var rt = window.BRAppRuntime;
        (group || []).forEach(function (b) {
            var key = String(b.book_key || '');
            if (!key || dupExcerpts[key] != null) { return; }
            dupExcerpts[key] = '';
            var url = rt.withKey(rt.apiUrl('/api/portal/books/' + encodeURIComponent(key) + '/preview?chars=260'));
            fetch(url, { headers: rt.apiHeaders(), cache: 'no-store' })
                .then(function (r) { return r.ok ? r.json() : {}; })
                .then(function (d) {
                    var text = String((d && d.preview) || '').replace(/\s+/g, ' ').trim().slice(0, 200);
                    dupExcerpts[key] = text;
                    var nodes = document.querySelectorAll('[data-dup-excerpt]');
                    for (var i = 0; i < nodes.length; i++) {
                        if (nodes[i].getAttribute('data-dup-excerpt') === key) {
                            nodes[i].textContent = text ? (text + '…') : '';
                        }
                    }
                })
                .catch(function () { dupExcerpts[key] = ''; });
        });
    }
    function renderDupMembers() {
        var box = $('dupMembers');
        if (!box) { return; }
        var g = dupGroups[dupActiveGroup];
        if (!g || !g.length) {
            box.innerHTML = '<div class="br-dup-empty">' + (L.portal_stats_none || '未发现异常') + '</div>';
            return;
        }
        var sorted = dupSortGroup(g);
        box.innerHTML = sorted.map(function (b) {
            var key = String(b.book_key || '');
            var progress = Number(b.reading_progress || 0);
            var meta = [
                '大小 ' + dupFmtSize(b.file_size),
                '添加 ' + dupFmtDate(b.add_date),
                b.author ? ('作者 ' + b.author) : '',
                b.format ? ('格式 ' + b.format) : '',
                progress > 0 ? ('进度 ' + progress.toFixed(1) + '%') : ''
            ].filter(Boolean).map(escapeHtml).join('<span>·</span>');
            var excerpt = dupExcerpts[key];
            var excerptHtml = excerpt == null
                ? '<div class="br-dup-excerpt" data-dup-excerpt="' + escapeHtml(key) + '"></div>'
                : '<div class="br-dup-excerpt" data-dup-excerpt="' + escapeHtml(key) + '">' +
                  escapeHtml(excerpt) + (excerpt ? '…' : '') + '</div>';
            return '<div class="br-dup-member" data-key="' + escapeHtml(key) + '">' +
                '<input type="checkbox" data-dup-check="' + escapeHtml(key) + '"' + (dupSelected[key] ? ' checked' : '') + '>' +
                '<div class="br-dup-member-main" data-dup-preview="' + escapeHtml(key) + '">' +
                '<strong>' + escapeHtml(dupBookTitle(b)) + '</strong>' +
                '<div class="br-dup-member-meta">' + meta + '</div>' + excerptHtml + '</div>' +
                '<div class="br-dup-member-actions">' +
                '<button type="button" class="br-dup-preview-btn" data-dup-preview="' + escapeHtml(key) + '">' +
                escapeHtml(L.portal_dup_preview || '预览更多') + '</button>' +
                '<button type="button" class="br-dup-editor-btn" data-dup-editor="' + escapeHtml(key) + '">' +
                escapeHtml(L.portal_dup_edit || '编辑') + '</button></div></div>';
        }).join('');
        loadDupExcerpts(sorted);
    }
    function renderDuplicateReview() {
        if (dupActiveGroup >= dupGroups.length) { dupActiveGroup = Math.max(0, dupGroups.length - 1); }
        renderDupSummary();
        renderDupGroups();
        renderDupMembers();
    }
    function openDuplicateReview(groups) {
        dupGroups = (groups || []).map(dupSortGroup).sort(function (a, b) {
            return b.length - a.length || dupGroupSize(b) - dupGroupSize(a);
        });
        dupActiveGroup = 0;
        var modal = $('duplicateReviewModal');
        if (modal) { modal.classList.add('open'); }
        renderDuplicateReview();
    }
    function closeDuplicateReview() {
        var modal = $('duplicateReviewModal');
        if (modal) { modal.classList.remove('open'); }
        closeDupPreview();
        closeDupEditorMenu();
    }
    function dupFindBook(key) {
        if (dupSelected[key]) { return dupSelected[key]; }
        for (var i = 0; i < dupGroups.length; i++) {
            for (var j = 0; j < dupGroups[i].length; j++) {
                if (String(dupGroups[i][j].book_key || '') === String(key)) { return dupGroups[i][j]; }
            }
        }
        return null;
    }
    function closeDupPreview() {
        var modal = $('dupPreviewModal');
        if (modal) { modal.classList.remove('open'); }
    }
    var dupEditorKey = '';
    function closeDupEditorMenu() {
        var m = $('dupEditorMenu');
        if (m) { m.hidden = true; }
        dupEditorKey = '';
    }
    function openDupEditorMenu(key, trigger) {
        var m = $('dupEditorMenu');
        if (!m || !trigger) { return; }
        dupEditorKey = key;
        m.hidden = false;
        var r = trigger.getBoundingClientRect();
        var w = m.offsetWidth || 148, h = m.offsetHeight || 76;
        var left = Math.max(8, Math.min(window.innerWidth - w - 8, r.right - w));
        var top = (r.bottom + h + 8 <= window.innerHeight) ? r.bottom + 6 : Math.max(8, r.top - h - 6);
        m.style.left = Math.round(left) + 'px';
        m.style.top = Math.round(top) + 'px';
    }
    function openDupEditor(key, kind) {
        closeDupEditorMenu();
        if (mode === 'local') { setTip('本地模式不支持编辑器'); return; }
        var rt = window.BRAppRuntime;
        var action = kind === 'system' ? 'system-editor' : 'editor';
        var url = rt.withKey(rt.apiUrl('/api/portal/books/' + encodeURIComponent(key) + '/' + action));
        setTip('正在打开编辑器…');
        fetch(url, { method: 'POST', headers: rt.apiHeaders(), cache: 'no-store' })
            .then(function (r) { return r.ok ? r.json() : {}; })
            .then(function (d) {
                if (kind === 'browser') {
                    if (!d || !d.url) { throw new Error((d && d.error) || '编辑器地址不可用'); }
                    window.open(d.url, '_blank', 'noopener');
                    setTip('编辑器已打开');
                } else {
                    if (!d || !d.success) { throw new Error((d && d.error) || '系统编辑器打开失败'); }
                    setTip('编辑器已打开');
                }
            })
            .catch(function (e) { setTip('编辑器打开失败：' + (e && e.message ? e.message : '未知错误')); });
    }
    function openDupPreview(key) {
        var b = dupFindBook(key);
        if (!b) { return; }
        var titleEl = $('dupPreviewTitle'), metaEl = $('dupPreviewMeta'), textEl = $('dupPreviewText');
        if (titleEl) { titleEl.textContent = dupBookTitle(b); }
        if (metaEl) {
            metaEl.textContent = '大小 ' + dupFmtSize(b.file_size) + ' · 添加 ' + dupFmtDate(b.add_date) +
                (b.author ? ' · 作者 ' + b.author : '') + (b.format ? ' · 格式 ' + b.format : '');
        }
        if (textEl) { textEl.textContent = (L.portal_stats_failed || '加载中…'); }
        var modal = $('dupPreviewModal');
        if (modal) { modal.classList.add('open'); }
        var readBtn = $('dupPreviewRead');
        if (readBtn) { readBtn.setAttribute('data-book-key', key); }
        if (mode === 'local') {
            if (textEl) { textEl.textContent = L.portal_dup_no_preview || '无法读取预览内容'; }
            return;
        }
        var rt = window.BRAppRuntime;
        var url = rt.withKey(rt.apiUrl('/api/portal/books/' + encodeURIComponent(key) + '/preview?chars=6000'));
        fetch(url, { headers: rt.apiHeaders(), cache: 'no-store' }).then(function (r) {
            if (!r.ok) { throw new Error('HTTP ' + r.status); }
            return r.json();
        }).then(function (d) {
            if (!d || !d.success) { throw new Error((d && d.error) || 'preview'); }
            if (titleEl) { titleEl.textContent = d.title || dupBookTitle(b); }
            if (metaEl) {
                metaEl.textContent = '大小 ' + dupFmtSize(d.file_size != null ? d.file_size : b.file_size) +
                    ' · 添加 ' + dupFmtDate(b.add_date) + (d.author ? ' · 作者 ' + d.author : '') +
                    (d.format ? ' · 格式 ' + d.format : '') +
                    (d.chapter_count ? ' · 章节约 ' + d.chapter_count : '');
            }
            if (textEl) {
                textEl.textContent = (d.preview || '') +
                    (d.truncated ? ('\n\n' + (L.portal_dup_preview_more || '（仅显示前 {n} 字）').replace('{n}', '6000')) : '');
            }
        }).catch(function () {
            if (textEl) { textEl.textContent = L.portal_dup_no_preview || '无法读取预览内容'; }
        });
    }
    function deleteSelectedDuplicates() {
        var keys = Object.keys(dupSelected);
        if (!keys.length || mode === 'local') { return; }
        var msg = (L.portal_dup_confirm || '确定将选中的 {n} 本书移入回收站吗？').replace('{n}', keys.length);
        if (!window.confirm(msg)) { return; }
        var delFile = !!($('dupDelFile') && $('dupDelFile').checked);
        var btn = $('dupDeleteSelected');
        if (btn) { btn.disabled = true; }
        var rt = window.BRAppRuntime;
        var chain = Promise.resolve();
        var okCount = 0;
        keys.forEach(function (key) {
            chain = chain.then(function () {
                var url = rt.withKey(rt.apiUrl('/api/portal/books/' + encodeURIComponent(key) +
                    (delFile ? '?delete_file=1' : '')));
                return fetch(url, { method: 'DELETE', headers: rt.apiHeaders(), cache: 'no-store' })
                    .then(function (r) { return r.json(); })
                    .then(function (d) {
                        if (d && d.success) {
                            okCount++;
                            delete dupSelected[key];
                            dupGroups = dupGroups.map(function (g) {
                                return g.filter(function (b) { return String(b.book_key || '') !== String(key); });
                            }).filter(function (g) { return g.length > 1; });
                        }
                    }).catch(function () {});
            });
        });
        chain.then(function () {
            setTip((L.portal_dup_deleted || '已移入回收站') + ' ' + okCount + '/' + keys.length);
            renderDuplicateReview();
            if (okCount) { loadBooks(1); }
        });
    }

    function renderLibraryStats(stats) {
        lastLibraryStats = stats;
        var body = $('libraryStatsBody');
        if (!body) { return; }
        var rows = [
            [L.portal_stats_total || '总藏书', stats.total, ''],
            [L.portal_stats_categories || '分类数', stats.categories, ''],
            [L.portal_stats_authors || '作者数', stats.authors, ''],
            [L.portal_stats_size || '总大小（MB）', stats.sizeMB, ''],
            [L.portal_stats_progressing || '有进度的书', stats.progressing, ''],
            [L.portal_stats_missing || '文件缺失', stats.missing.length, ''],
            [L.portal_stats_duplicates || '疑似重复', stats.duplicates.length, stats.duplicates.length ? ' br-stats-clickable' : '']
        ];
        var html = rows.map(function (row) {
            var attr = row[2] ? (' class="br-stats-row' + row[2] + '" data-open-dups="1" title="' +
                escapeHtml(L.portal_dup_review || '点击人工排查') + '"') : ' class="br-stats-row"';
            return '<div' + attr + '><span>' + row[0] + '</span><strong>' + row[1] + '</strong></div>';
        }).join('');
        function names(list) {
            return list.slice(0, 5).map(function (b) {
                return String(b.title || b.novel_title || b.name || '');
            }).join('、');
        }
        if (stats.missing.length) {
            html += '<p class="br-stats-note">' + (L.portal_stats_missing_hint || '文件缺失：') + names(stats.missing) + '</p>';
        }
        if (stats.duplicates.length) {
            html += '<p class="br-stats-note">' + (L.portal_stats_duplicate_hint || '疑似重复：') +
                stats.duplicates.slice(0, 5).map(function (g) {
                    return names(g) + ' (' + g.length + ')';
                }).join('；') +
                ' <button type="button" class="br-dup-preview-btn" data-open-dups="1">' +
                escapeHtml(L.portal_dup_review || '点击人工排查') + '</button></p>';
        }
        if (!stats.missing.length && !stats.duplicates.length) {
            html += '<p class="br-stats-note">' + (L.portal_stats_none || '未发现异常') + '</p>';
        }
        body.innerHTML = html;
    }

    function openLibraryStats() {
        var modal = $('libraryStatsModal');
        if (!modal) { return; }
        modalReturnFocus = document.activeElement;
        modal.classList.add('open');
        statsSource().then(function (list) {
            renderLibraryStats(computeLibraryStats(list));
        }).catch(function () {
            var body = $('libraryStatsBody');
            if (body) { body.textContent = L.portal_stats_failed || '统计加载失败'; }
        });
    }

    function closeLibraryStats() {
        var modal = $('libraryStatsModal');
        if (!modal || !modal.classList.contains('open')) { return; }
        modal.classList.remove('open');
        if (modalReturnFocus && document.contains(modalReturnFocus) && modalReturnFocus.focus) { modalReturnFocus.focus(); }
        modalReturnFocus = null;
    }

    function bind() {
        var sortSel = $('portalSort'), groupSel = $('portalGroup');
        if (sortSel) {
            sortSel.addEventListener('change', function () {
                portalSort = sortSel.value;
                clearHeaderSort();
                writeStore(SORT_STORE, portalSort);
                loadBooks(1);
            });
        }
        if (groupSel) {
            groupSel.addEventListener('change', function () {
                portalGroup = groupSel.value;
                clearHeaderSort();
                writeStore(GROUP_STORE, portalGroup);
                loadBooks(1);
            });
        }
        var smartSave = $('portalSmartSave'), smartApply = $('portalSmartApply'), smartDelete = $('portalSmartDelete');
        if (smartSave) { smartSave.addEventListener('click', function () { withBusy(smartSave, saveSmartList); }); }
        if (smartApply) { smartApply.addEventListener('click', function () { withBusy(smartApply, applySmartList); }); }
        if (smartDelete) { smartDelete.addEventListener('click', function () { withBusy(smartDelete, deleteSmartList); }); }
        var statsBtn = $('libraryStatsBtn'), statsClose = $('libraryStatsClose');
        if (statsBtn) { statsBtn.addEventListener('click', openLibraryStats); }
        if (statsClose) { statsClose.addEventListener('click', closeLibraryStats); }
        var statsBody = $('libraryStatsBody');
        if (statsBody) {
            statsBody.addEventListener('click', function (e) {
                if (e.target.closest && e.target.closest('[data-open-dups]')) {
                    openDuplicateReview(lastLibraryStats ? lastLibraryStats.duplicates : []);
                }
            });
        }
        var dupClose = $('dupReviewClose'), dupDel = $('dupDeleteSelected');
        if (dupClose) { dupClose.addEventListener('click', closeDuplicateReview); }
        if (dupDel) { dupDel.addEventListener('click', deleteSelectedDuplicates); }
        var dupGroupsEl = $('dupGroups'), dupMembersEl = $('dupMembers');
        if (dupGroupsEl) {
            dupGroupsEl.addEventListener('click', function (e) {
                var btn = e.target.closest ? e.target.closest('[data-dup-group]') : null;
                if (!btn) { return; }
                dupActiveGroup = parseInt(btn.getAttribute('data-dup-group'), 10) || 0;
                closeDupEditorMenu();
                renderDupGroups();
                renderDupMembers();
            });
        }
        if (dupMembersEl) {
            dupMembersEl.addEventListener('change', function (e) {
                var cb = e.target;
                if (!cb || cb.getAttribute('data-dup-check') == null) { return; }
                var key = cb.getAttribute('data-dup-check');
                if (cb.checked) { dupSelected[key] = dupFindBook(key) || {}; }
                else { delete dupSelected[key]; }
                renderDupSummary();
                renderDupGroups();
            });
            dupMembersEl.addEventListener('click', function (e) {
                var ed = e.target.closest ? e.target.closest('[data-dup-editor]') : null;
                if (ed) {
                    var ek = ed.getAttribute('data-dup-editor');
                    var m = $('dupEditorMenu');
                    if (m && !m.hidden && dupEditorKey === ek) { closeDupEditorMenu(); }
                    else { openDupEditorMenu(ek, ed); }
                    return;
                }
                var el = e.target.closest ? e.target.closest('[data-dup-preview]') : null;
                if (el) { closeDupEditorMenu(); openDupPreview(el.getAttribute('data-dup-preview')); }
            });
            dupMembersEl.addEventListener('scroll', closeDupEditorMenu, true);
        }
        var dupEditorMenuEl = $('dupEditorMenu');
        if (dupEditorMenuEl) {
            dupEditorMenuEl.addEventListener('click', function (e) {
                var b = e.target.closest ? e.target.closest('[data-dup-editor-kind]') : null;
                if (!b || !dupEditorKey) { return; }
                var key = dupEditorKey, kind = b.getAttribute('data-dup-editor-kind');
                openDupEditor(key, kind);
            });
        }
        document.addEventListener('click', function (e) {
            if (!dupEditorKey) { return; }
            var m = $('dupEditorMenu');
            var inMenu = m && e.target.closest && e.target.closest('#dupEditorMenu');
            var inTrigger = e.target.closest && e.target.closest('[data-dup-editor]');
            if (!inMenu && !inTrigger) { closeDupEditorMenu(); }
        });
        document.addEventListener('keydown', function (e) {
            if (e.key === 'Escape' && dupEditorKey) { closeDupEditorMenu(); }
        });
        var dupPreviewClose = $('dupPreviewClose'), dupPreviewRead = $('dupPreviewRead');
        if (dupPreviewClose) { dupPreviewClose.addEventListener('click', closeDupPreview); }
        if (dupPreviewRead) {
            dupPreviewRead.addEventListener('click', function () {
                var k = dupPreviewRead.getAttribute('data-book-key');
                if (!k) { return; }
                closeDupPreview();
                closeDuplicateReview();
                var b = dupFindBook(k);
                if (window.BRAppRouter) {
                    window.BRAppRouter.showReader(k, '', true, b ? dupBookTitle(b) : '');
                }
            });
        }
        var backupExport = $('backupExportBtn'), backupImport = $('backupImportBtn'), backupInput = $('backupImportInput');
        if (backupExport) { backupExport.addEventListener('click', function () { withBusy(backupExport, exportLibraryBackup); }); }
        if (backupImport && backupInput) {
            backupImport.addEventListener('click', function () { backupInput.click(); });
            backupInput.addEventListener('change', function () {
                if (backupInput.files && backupInput.files[0]) {
                    withBusy(backupImport, function () { return importLibraryBackup(backupInput.files[0]); });
                }
                backupInput.value = '';
            });
        }
        var undoBtn = $('undoDeleteBtn');
        if (undoBtn) { undoBtn.addEventListener('click', function () { withBusy(undoBtn, undoLocalDelete); }); }
        var recentAll = $('recentViewAll');
        if (recentAll) {
            recentAll.addEventListener('click', function () {
                portalSort = 'recent';
                clearHeaderSort();
                writeStore(SORT_STORE, portalSort);
                applyOrganizeControls();
                loadBooks(1);
                var grid = $('bookGrid');
                if (grid && grid.scrollIntoView) { grid.scrollIntoView({ behavior: 'smooth', block: 'start' }); }
            });
        }
        $('refreshBtn').addEventListener('click', function () {
            organizedIndexCache = null;
            loadBooks(1);
        });
        var exportBtn = $('exportNotesBtn'), exportMdBtn = $('exportNotesMdBtn');
        var importBtn = $('importNotesBtn'), importInput = $('importNotesInput');
        if (exportBtn) { exportBtn.addEventListener('click', function () { exportNotes('json'); }); }
        if (exportMdBtn) { exportMdBtn.addEventListener('click', function () { exportNotes('markdown'); }); }
        if (importBtn && importInput) {
            importBtn.addEventListener('click', function () { importInput.click(); });
            importInput.addEventListener('change', function () {
                if (importInput.files && importInput.files[0]) { importNotesFile(importInput.files[0]); }
                importInput.value = '';
            });
        }
        $('portalFilterBtn').addEventListener('click', openPortalFilter);
        var uploadBtn = $('uploadBtn'), uploadInput = $('uploadInput');
        if (uploadBtn && uploadInput) {
            uploadBtn.addEventListener('click', function () { uploadInput.click(); });
            uploadInput.addEventListener('change', function () {
                uploadFiles(uploadInput.files);
                uploadInput.value = '';
            });
        }
        $('searchInput').addEventListener('input', function () {
            setAuthorFilter('', false);
            if (searchTimer) { clearTimeout(searchTimer); }
            searchTimer = setTimeout(function () { loadBooks(1); }, 250);
        });
        var authorClear = $('authorFilterClear');
        if (authorClear) { authorClear.addEventListener('click', function () { setAuthorFilter('', true); }); }
        PAGERS.forEach(function (p) {
            var prev = $(p.prev), next = $(p.next);
            if (prev) { prev.addEventListener('click', function () { goPage(page - 1); }); }
            if (next) { next.addEventListener('click', function () { goPage(page + 1); }); }
            var jump = $(p.jump), go = $(p.go);
            if (jump) {
                jump.addEventListener('keydown', function (e) {
                    if (e.key === 'Enter') { e.preventDefault(); jumpToPage(p); }
                });
            }
            if (go) { go.addEventListener('click', function () { jumpToPage(p); }); }
        });
        $('tabHistory').addEventListener('click', function () { setMode('history'); });
        $('tabLocal').addEventListener('click', function () { setMode('local'); });
        $('tabNetwork').addEventListener('click', function () { setMode('network'); });
        var manageBtn = $('manageLocalBtn');
        if (manageBtn) { manageBtn.addEventListener('click', function () { setManageMode(!manageMode); }); }
        var selectAll = $('localSelectAll');
        if (selectAll) {
            selectAll.addEventListener('change', function () {
                Array.prototype.forEach.call(document.querySelectorAll('#bookGrid .book-card'), function (card) {
                    var k = card.getAttribute('data-book-key');
                    if (!k) { return; }
                    var cb = card.querySelector('.br-card-checkbox');
                    if (!cb) { return; }
                    cb.checked = selectAll.checked;
                    cb.dispatchEvent(new Event('change'));
                });
            });
        }
        var delSel = $('localDeleteSelected');
        if (delSel) { delSel.addEventListener('click', function () {
            if (mode === 'history') { deleteHistoryBooks(selectedBooks, false); }
            else { deleteLocalBooks(selectedBooks, false); }
        }); }
        var delAll = $('localDeleteAll');
        if (delAll) { delAll.addEventListener('click', function () {
            if (mode === 'history') { deleteHistoryBooks(null, true); }
            else { deleteLocalBooks(null, true); }
        }); }
        var mngExit = $('localManageExit');
        if (mngExit) { mngExit.addEventListener('click', function () { setManageMode(false); }); }
        $('brMobileNav').addEventListener('click', function (e) {
            var btn = e.target.closest ? e.target.closest('button[data-nav]') : null;
            if (!btn) { return; }
            var which = btn.getAttribute('data-nav');
            Array.prototype.forEach.call($('brMobileNav').querySelectorAll('button'), function (b) { b.classList.remove('active'); });
            btn.classList.add('active');
            if (which === 'settings') { openSettings(); }
            else { closeSettings(); setMode(which === 'offline' ? 'local' : 'network'); }
        });
        $('settingsBack').addEventListener('click', closeSettings);
        var portalSettingsBtn = $('portalSettingsBtn');
        if (portalSettingsBtn) { portalSettingsBtn.addEventListener('click', openSettings); }
        window.addEventListener('hashchange', function () { if (location.hash !== '#settings') { closeSettings(); } });
        if (location.hash === '#settings') { openSettings(); }
        $('saveConnBtn').addEventListener('click', function () {
            var url = $('backendInput').value.trim().replace(/\/+$/, '');
            safe(function () {
                if (url) { localStorage.setItem(BACK_STORE, url); } else { localStorage.removeItem(BACK_STORE); }
                localStorage.setItem(KEY_STORE, $('keyInput').value || '');
            });
            loadBooks(1);
        });
        $('clearCacheBtn').addEventListener('click', function () {
            safe(function () {
                localStorage.removeItem(CACHE_KEY);
                localStorage.removeItem(CACHE_TIME_KEY);
            });
            openDB().then(function (db) {
                var tx = db.transaction([STORE, INDEX_STORE], 'readwrite');
                tx.objectStore(STORE).clear();
                tx.objectStore(INDEX_STORE).clear();
                tx.oncomplete = function () { db.close(); offlineBooks = []; loadBooks(1); };
            }).catch(function () {});
            if (window.caches) { caches.keys().then(function (ks) { ks.forEach(function (k) { caches.delete(k); }); }); }
            $('clearCacheBtn').textContent = L.portal_cleared;
        });
        $('fontSizeInput').addEventListener('input', function () { $('fontSizeValue').textContent = this.value; saveSettings(); });
        $('lineHeightInput').addEventListener('input', function () { $('lineHeightValue').textContent = (this.value / 10).toFixed(1); saveSettings(); });
        $('darkInput').addEventListener('change', saveSettings);
        var refreshInput = $('refreshIntervalInput');
        if (refreshInput) {
            refreshInput.addEventListener('change', function () {
                var v = parseInt(this.value, 10);
                if (!isFinite(v) || v < 1) { v = REFRESH_DEFAULT; }
                this.value = v;
                safe(function () { localStorage.setItem(REFRESH_KEY, String(v)); });
                restartAutoRefresh();
                if (L.portal_refresh_saved) { setTip(L.portal_refresh_saved); }
            });
        }
        function closeOfflineReader() {
            $('offlineReader').classList.remove('open');
            $('portalRoot').style.display = '';
            var scrollNav = document.querySelector('.br-scroll-nav');
            if (scrollNav) { scrollNav.style.display = ''; }
        }
        $('offlineBack').addEventListener('click', closeOfflineReader);
        $('offlineToolbar').addEventListener('click', function (e) {
            var btn = e.target && e.target.closest ? e.target.closest('button[data-offline-action]') : null;
            if (!btn) { return; }
            var action = btn.getAttribute('data-offline-action');
            if (action === 'library') { closeOfflineReader(); return; }
            if (action === 'top') { $('offlineReader').scrollTop = 0; return; }
            if (action === 'bottom') { var r = $('offlineReader'); r.scrollTop = r.scrollHeight; return; }
            if (action === 'fontDown' || action === 'fontUp') {
                var fi = $('fontSizeInput');
                fi.value = Math.max(12, Math.min(32, parseInt(fi.value, 10) + (action === 'fontUp' ? 2 : -2)));
                $('fontSizeValue').textContent = fi.value;
            } else if (action === 'lineDown' || action === 'lineUp') {
                var li = $('lineHeightInput');
                li.value = Math.max(12, Math.min(28, parseInt(li.value, 10) + (action === 'lineUp' ? 1 : -1)));
                $('lineHeightValue').textContent = (parseInt(li.value, 10) / 10).toFixed(1);
            } else if (action === 'night') {
                $('darkInput').checked = !$('darkInput').checked;
            }
            saveSettings();
        });
        setInterval(checkNet, 30000);
    }

    function init() {
        document.body.classList.add('br-web');
        /* 清掉 v1 书库缓存：里面保存过真实物理路径 */
        safe(function () {
            localStorage.removeItem('br_portal_books');
            localStorage.removeItem('br_portal_books_synced_at');
        });
        /* 先完成书库初始化（事件绑定 + 数据加载），再处理直达阅读路由。
           旧实现在 autoBook/start() 命中后直接 return，跳过了 bind()/loadBooks()，
           导致从阅读页返回书库时三个 tab 全空、必须整页刷新。初始化只渲染
           书库 DOM（bookGrid），与 reader 视图互不干扰，可安全提前。 */
        loadOrganizeState();
        applyOrganizeControls();
        bind();
        restartAutoRefresh();
        paintNet();
        /* 立即探测后端并刷新在线徽章：netOnline 初始为 false，若只 paintNet 不 checkNet，
           页面刚打开会一直显示「离线」，要等 setInterval(checkNet,30000) 30 秒后才纠正。
           这会让后端明明在线时，从网络书籍 tab 点书被误判为离线、降级简化面板。 */
        checkNet();
        setMode(mode);
        loadOfflineBooks();
        /* 预热本地书列表缓存：init 时后台读一次全量，用户首次切到本地 tab 直接命中，
           不再重复执行昂贵的 getAll()（每条记录含完整正文/blob）。 */
        if (window.BRDataSource && window.BRDataSource.local) {
            window.BRDataSource.local.listBooks();
        }
        if ('serviceWorker' in navigator && (location.protocol === 'http:' || location.protocol === 'https:')) {
            navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(function () {});
        }
        /* 统一入口：?book=<公开标识> 直接进入统一 App Shell 的阅读视图。 */
        var autoBook = safe(function () { return new URLSearchParams(location.search).get('book') || ''; });
        if (autoBook && OFFLINE) {
            var target = OFFLINE_BOOKS.filter(function (b) { return b.book_key === autoBook; })[0];
            if (target && target.reader_url) {
                window.BRAppRouter.showReader(autoBook, target.reader_url, false, target.title || '');
                return;
            }
        }
        if (window.BRAppRouter && window.BRAppRouter.start()) { return; }
        if (autoBook && window.BRAppRouter) {
            window.BRAppRouter.showReader(autoBook, '', false);
            return;
        }
    }
    if (document.readyState === 'loading') { document.addEventListener('DOMContentLoaded', init); } else { init(); }
})();
"""


def build_portal_html(locale: Optional[str] = None, secret: str = "",
                      startup_password_enabled: bool = False,
                      startup_password: str = "",
                      offline_books: Optional[list] = None,
                      backend_url: str = "") -> str:
    """生成局域网书库入口页（在线 / 离线共用同一页面）。

    Args:
        locale: 界面语言；None 时读取全局 i18n。
        secret: 后端接口密钥，仅作为首次访问的默认值写入页面（之后由 localStorage 覆盖）。
        startup_password_enabled: 是否开启浏览器阅读器开屏密码。
        startup_password: 设置中心配置的开屏密码（仅注入 SHA-256 摘要，不注入明文）。

    Returns:
        完整的 HTML 字符串。
    """
    from src.utils import portal_management_web as _mgmt
    labels = get_labels(locale)
    lang = "zh-CN" if (locale or "zh_CN") == "zh_CN" else "en"
    try:
        from src.core.book_categories import load_category_rules
        category_rules = load_category_rules()
    except Exception:
        category_rules = {}
    replacements = {
        "__LANG__": lang,
        "__APP_RUNTIME_JS__": SYNC_QUEUE_JS + "\n" + APP_RUNTIME_JS,
        "__DATA_SOURCE_JS__": DATA_SOURCE_JS,
        "__APP_SHELL_CSS__": APP_SHELL_CSS,
        "__APP_ROUTER_JS__": APP_ROUTER_JS,
        "__TITLE_GUARD_JS__": TITLE_GUARD_JS,
        "__LABELS_JSON__": _js_json(labels),
        "__SECRET_JSON__": _js_json(secret or ""),
        "__OFFLINE_MODE__": "true" if offline_books is not None else "false",
        "__OFFLINE_BOOKS_JSON__": _js_json(offline_books or []),
        "__BACKEND_URL_JSON__": _js_json(backend_url or ""),
        "__RESPONSIVE_CSS__": RESPONSIVE_CSS,
        "__PORTAL_CSS__": PORTAL_CSS,
        "__PORTAL_MGMT_CSS__": _mgmt.PORTAL_MGMT_CSS,
        "__PORTAL_MGMT_HTML__": _mgmt.PORTAL_MGMT_HTML,
        "__PORTAL_MGMT_JS__": _mgmt.PORTAL_MGMT_JS,
        "__PORTAL_JS__": CATEGORY_CLASSIFIER_JS.replace(
            "__CATEGORY_RULES__", _js_json(category_rules)
        ) + "\n" + _PORTAL_JS,
        "__STARTUP_GATE_EARLY__": render_startup_gate_early_js(
            bool(startup_password_enabled), startup_password_hash(startup_password)),
        "__STARTUP_GATE_CSS__": STARTUP_GATE_CSS,
        "__STARTUP_GATE_HTML__": STARTUP_GATE_HTML,
        "__STARTUP_GATE_JS__": STARTUP_GATE_JS,
        "__SCROLL_NAV_CSS__": SCROLL_NAV_CSS,
        "__SCROLL_NAV_HTML__": SCROLL_NAV_HTML,
        "__SCROLL_NAV_JS__": SCROLL_NAV_JS,
        "__PORTAL_TITLE__": labels["portal_title"],
        "__PORTAL_TAGLINE__": labels["portal_tagline"],
        "__PORTAL_COUNT__": labels["portal_count"].replace("%d", "0"),
        "__PORTAL_SEARCH__": labels["portal_search"],
        "__PORTAL_PAGE_LABEL__": labels["portal_page_label"],
        "__PORTAL_PREV__": labels["portal_prev"],
        "__PORTAL_NEXT__": labels["portal_next"],
        "__PORTAL_JUMP__": labels["portal_jump"],
        "__PORTAL_JUMP_GO__": labels["portal_jump_go"],
        "__PORTAL_AUTHOR_FILTER__": labels["portal_author_filter"],
        "__PORTAL_AUTHOR_CLEAR__": labels["portal_author_clear"],
        "__PORTAL_REFRESH__": labels["portal_refresh"],
        "__PORTAL_UPLOAD__": labels["portal_upload"],
        "__PORTAL_EXPORT_NOTES__": labels["portal_export_notes"],
        "__PORTAL_EXPORT_NOTES_MD__": labels["portal_export_notes_md"],
        "__PORTAL_IMPORT_NOTES__": labels["portal_import_notes"],
        "__PORTAL_EMPTY__": labels["portal_empty"],
        "__PORTAL_ONLINE_BOOKS__": labels["portal_online_books"],
        "__PORTAL_OFFLINE_BOOKS__": labels["portal_offline_books"],
        "__PORTAL_HISTORY__": labels["portal_history"],
        "__PORTAL_LOCAL_BOOKS__": labels["portal_local_books"],
        "__PORTAL_NETWORK_BOOKS__": labels["portal_network_books"],
        "__PORTAL_FILTER__": labels["portal_filter"],
        "__PORTAL_SORT__": labels["portal_sort"],
        "__PORTAL_GROUP__": labels["portal_group"],
        "__PORTAL_SMART_SELECT__": labels["portal_smart_select"],
        "__PORTAL_SMART_SAVE__": labels["portal_smart_save"],
        "__PORTAL_SMART_APPLY__": labels["portal_smart_apply"],
        "__PORTAL_SMART_DELETE__": labels["portal_smart_delete"],
        "__PORTAL_RECENT_TITLE__": labels["portal_recent_title"],
        "__PORTAL_RECENT_VIEW_ALL__": labels["portal_recent_view_all"],
        "__PORTAL_STATS__": labels["portal_stats"],
        "__PORTAL_STATS_TITLE__": labels["portal_stats_title"],
        "__PORTAL_DUP_TITLE__": labels["portal_dup_title"],
        "__PORTAL_DUP_DESC__": labels["portal_dup_desc"],
        "__PORTAL_DUP_DEL_FILE__": labels["portal_dup_del_file"],
        "__PORTAL_DUP_DELETE__": labels["portal_dup_delete"],
        "__PORTAL_DUP_READ__": labels["portal_dup_read"],
        "__PORTAL_DUP_EDIT_BROWSER__": labels["portal_dup_edit_browser"],
        "__PORTAL_DUP_EDIT_SYSTEM__": labels["portal_dup_edit_system"],
        "__PORTAL_BACKUP_EXPORT__": labels["portal_backup_export"],
        "__PORTAL_BACKUP_IMPORT__": labels["portal_backup_import"],
        "__PORTAL_UNDO_DELETE__": labels["portal_undo_delete"],
        "__PORTAL_FILTER_TITLE__": labels["portal_filter_title"],
        "__PORTAL_FILTER_DESC__": labels["portal_filter_desc"],
        "__PORTAL_FILTER_CATEGORIES__": labels["portal_filter_categories"],
        "__PORTAL_NO_CATEGORY__": labels["portal_no_category"],
        "__PORTAL_FILTER_AUTHOR__": labels["portal_filter_author"],
        "__PORTAL_FILTER_TAGS__": labels["portal_filter_tags"],
        "__PORTAL_FILTER_FILE__": labels["portal_filter_file"],
        "__PORTAL_FILTER_PINYIN__": labels["portal_filter_pinyin"],
        "__PORTAL_FILTER_ANY__": labels["portal_filter_any"],
        "__PORTAL_FILTER_NO__": labels["portal_filter_no"],
        "__PORTAL_FILTER_HAS__": labels["portal_filter_has"],
        "__PORTAL_FILTER_SIZE__": labels["portal_filter_size"],
        "__PORTAL_FILTER_MIN__": labels["portal_filter_min"],
        "__PORTAL_FILTER_MAX__": labels["portal_filter_max"],
        "__PORTAL_FILTER_ADDED__": labels["portal_filter_added"],
        "__PORTAL_FILTER_TITLE_LEN__": labels["portal_filter_title_len"],
        "__PORTAL_FILTER_APPLY__": labels["portal_filter_apply"],
        "__PORTAL_FILTER_RESET__": labels["portal_filter_reset"],
        "__PORTAL_SETTINGS__": labels["portal_settings"],
        "__PORTAL_AUTO_REFRESH__": labels["portal_auto_refresh"],
        "__PORTAL_AUTO_REFRESH_HINT__": labels["portal_auto_refresh_hint"],
        "__PORTAL_CLEAR_CACHE__": labels["portal_clear_cache"],
        "__PORTAL_LOADING__": labels["portal_loading"],
        "__PORTAL_MANAGE_LOCAL__": labels["portal_manage_local"],
        "__PORTAL_SELECT_ALL__": labels["portal_select_all"],
        "__PORTAL_DELETE_SELECTED__": labels["portal_delete_selected"],
        "__PORTAL_DELETE_ALL__": labels["portal_delete_all"],
        "__PORTAL_CANCEL__": labels["portal_cancel"],
        "__LIBRARY__": labels["library"],
        "__NETWORK__": labels["network"],
        "__BACKEND__": labels["backend"],
        "__API_KEY__": labels["api_key"],
        "__SAVE__": labels["save"],
        "__OFFLINE_HINT__": labels["offline_hint"],
        "__APPEARANCE__": labels["appearance"],
        "__FONT_SIZE__": labels["font_size"],
        "__LINE_HEIGHT__": labels["line_height"],
        "__NIGHT_MODE__": labels["night_mode"],
        "__ONLINE__": labels["online"],
        "__OFFLINE__": labels["offline"],
    }
    html = _PORTAL_TEMPLATE
    for token, value in replacements.items():
        html = html.replace(token, value)
    return html
