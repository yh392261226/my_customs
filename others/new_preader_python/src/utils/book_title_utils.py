"""
书名清洗工具：提取核心书名，去除章节号、作者信息、子标题等干扰因素。

供书名相似度比较、重复书籍分组等场景复用，与 UI 层解耦。
"""
from __future__ import annotations

import re

from src.utils.string_utils import normalize_match_text

# ─── 书名尾部附加片段 ───
# 部分书籍的完整标题在书名之后还带有一段固定的附加文字（来源标注、章节
# 索引页常见短语、域名等）。这段文字会在多本书中重复出现，把彼此无关的
# 书名拉成高相似度，因此在比较前需要先剥离。
# 命中后从「最早出现位置」截断，并连带剥掉前面的短分类标签（如「-都市-」）。
# 注意：只有命中本表才触发尾部标签剥离，避免误伤「半缘-陌上花开」这类正常书名。
TITLE_SUFFIX_PATTERNS = [
    # 常见的尾部固定片段（繁体已由 normalize_match_text 统一为简体，英文已 casefold）
    re.compile(r'爱丽丝书屋'),
    re.compile(r'风雪文学'),
    re.compile(r'全属性免费小说创作网站'),
    re.compile(r'笔趣阁|起点中文网|创世中文网|纵横中文网|晋江文学城|书旗小说|番茄小说|17k小说网'),
    # 固定短语模板（组合词，单个「免费」等不会命中）
    re.compile(r'免费(?:观看|阅读|下载|在线|全文)[^\s_|｜\-–—]{0,30}?小说'),
    re.compile(r'最新网址|无弹窗|全本免费|全集完结|无广告|txt下载|txt全集'),
    re.compile(r'黄色小说|成人小说网'),
    # 域名片段，如 (alicesw.com)
    re.compile(r'\b[a-z0-9]{4,}\s*\.\s*(?:com|net|org|cc|xyz)\b', re.I),
]

# 尾部短分类标签：「-都市」「| 分类」等，仅在命中尾部附加片段后剥离
_TAIL_TAG_RE = re.compile(r'[-–—_|｜]\s*[^-–—_|｜]{1,6}\s*$')


def strip_title_suffix(title: str) -> str:
    """剥离完整标题中书名之后的附加文字及前置分类标签。

    只有命中 :data:`TITLE_SUFFIX_PATTERNS` 时才做截断，避免把正常书名里的
    「都市」「免费」等词误删。未命中时原样返回，不改动输入。

    示例:
        '一切为了繁衍-都市-爱丽丝书屋 (ALICESW.COM) - 全属性免费小说创作网站'
            -> '一切为了繁衍'
        '18歲房東智取眾美女房客 | 風雪文學' -> '18岁房东智取众美女房客'
    """
    if not title:
        return ""
    cut = len(title)
    for pattern in TITLE_SUFFIX_PATTERNS:
        match = pattern.search(title)
        if match and match.start() < cut:
            cut = match.start()
    if cut >= len(title):
        return title

    trailing = ' -_|｜–—·~～.、,:：'
    head = title[:cut].rstrip(trailing)
    # 附加文字前常带分类标签，如「-都市-」「-NTR-」；最多剥 3 层，
    # 且保证剥完后仍留有至少 3 个字符，避免把整本书名清空。
    for _ in range(3):
        match = _TAIL_TAG_RE.search(head)
        if not match or len(head) - len(match.group(0)) < 3:
            break
        head = head[:match.start()].rstrip(trailing)
    return head


# ─── 章节模式正则（按优先级排序） ───
CHAPTER_PATTERNS = [
    # （序-数字）如（序-21）、（序-6）
    re.compile(r'[（(]\s*序\s*[-–—－]\s*(\d+)\s*[）)]'),
    # （数字.数字-数字.数字）如（1.1-2.155）— 子章节范围
    re.compile(r'[（(]\s*(\d+\.\d+)\s*[-–—－]\s*(\d+\.\d+)[^）)]*[）)]'),
    # （数字-数字+附加内容）如（1-14+番外 欣然篇之迷奸表哥）、（1-47）、(1－28)
    re.compile(r'[（(]\s*(\d+)\s*[-–—－]\s*(\d+)[^）)]*[）)]'),
    # （数字）单独
    re.compile(r'[（(]\s*(\d+)\s*[）)]'),
    # 第X章 / 第X卷 / 第X节
    re.compile(r'\s*第\s*[\d一二三四五六七八九十百千万]+\s*[章节卷部篇集回]\s*'),
    # 第X卷 / 第X部
    re.compile(r'\s*第\s*[\d一二三四五六七八九十百千万]+\s*[卷部篇集回]\s*'),
    # 上/中/下/全
    re.compile(r'\s*[（(]?\s*(?:上|中|下|全|完结|完)\s*[）)]?\s*$'),
    # 罗马数字 ⅠⅡⅢⅣⅤ
    re.compile(r'\s*[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]\s*$'),
    # 缺章描述（须在数字范围规则之前，否则 "5-20 缺 6-8" 会先被剥掉 6-8 只剩"缺"）
    re.compile(r'\s*缺\s*\d+\s*[-–—－]?\s*\d*\s*[章节回卷话篇]?\s*$'),
    re.compile(r'\s*缺\s*\d+\s*[章节回卷话篇]?\s*$'),
    re.compile(r'\s*缺[章节回卷话篇]?\s*$'),
    # 末尾 "全X章 / 共X章 / X章完"
    re.compile(r'\s*(?:全|共)\s*\d+\s*[章节回卷话篇]\s*(?:完)?\s*$'),
    # 末尾空格+数字范围 如 " 3-4"、" 1-46"
    re.compile(r'\s+\d+\s*[-–—－]\s*\d+\s*$'),
    # 末尾纯数字或数字范围
    re.compile(r'\s*[-–—－]?\s*\d+\s*$'),
    # 末尾空格+数字
    re.compile(r'\s+\d{1,3}\s*$'),
]


def remove_chapter_info(title: str) -> str:
    """移除章节信息，返回用于比较的书名。"""
    if not title:
        return ""

    result = normalize_match_text(title.strip(), collapse_spaces=False)

    # 反复应用直到稳定：某些组合（如「第二卷 32-36」）需先剥离卷标，
    # 内部的数字范围（32-36）才暴露出来被后续规则命中；单次扫描会残留数字。
    prev = None
    for _ in range(6):
        for pattern in CHAPTER_PATTERNS:
            result = pattern.sub('', result).strip()
        if result == prev:
            break
        prev = result

    result = re.sub(r'\s+', ' ', result).strip()
    result = result.rstrip('。-—（）()[]{}\u3010\u3011')
    return result


def normalize_book_title(title: str) -> str:
    """
    提取核心书名作为分组/比较键。

    处理流程：
    1. 剥离章节信息（1-2、30、第一章、第 1 回、5-20 缺 6-8、全 20 章等）
    2. 剥离书名之后的附加文字与域名等尾部片段（strip_title_suffix）
    3. 去除作者信息（作者：ABC、作者ABC、作 ABC、作：ABC、译:XYZ 等）
    4. 仅在「句子型标点」处截断主标题（，。？！；：、… 等）
    5. 破折号仅在后接长描述时截断
    6. 去除包裹符号 《》【】「」[]（）
    7. 去掉连接型符号，把复合书名连成整体
    8. 只保留中英文和数字

    示例:
        【我都三十五了，系统怎么才来】3-4  -> 我都三十五了
        【半缘-陌上花开】（序-21）作者：修道 -> 半缘陌上花开
        一切为了繁衍-都市-爱丽丝书屋 (ALICESW.COM) -> 一切为了繁衍
        18歲房東智取眾美女房客 | 風雪文學 -> 18岁房东智取众美女房客
    """
    if not title:
        return ""

    result = normalize_match_text(title.strip(), collapse_spaces=False)

    result = remove_chapter_info(result)
    result = strip_title_suffix(result)

    # 去除作者信息及之后内容
    for sep in ('译者', '作者', '作', '译'):
        author_idx = result.find(sep)
        if author_idx > 0:
            result = result[:author_idx]
            break

    # 仅在句子型标点处截断主标题（连接型符号不截断）
    for sep in ('，', ',', '。', '？', '?', '！', '!', '；', ';', '：', ':', '、', '…', '...'):
        idx = result.find(sep)
        if idx >= 2:
            result = result[:idx].strip()
            break

    # 破折号：仅当其后是长描述才截断
    for sep in ('—', '－', '~', '～'):
        idx = result.find(sep)
        if idx < 2:
            continue
        before = result[:idx].rstrip()
        after = result[idx + 1:].lstrip()
        if before and after and before[-1].isdigit() and after[0].isdigit():
            continue
        if len(after) >= max(4, len(before)):
            result = before.strip()
            break

    for ch in ('【', '】', '《', '》', '「', '」', '[', ']', '（', '）', '(', ')'):
        result = result.replace(ch, '')

    result = result.rstrip('·…。.~～ ')
    result = re.sub(r'[\s.\-_·~～,，]+', '', result)
    result = re.sub(
        r'[^\u4e00-\u9fff\u3400-\u4dbf\U00020000-\U0002a6dfa-zA-Z\d]',
        '', result,
    )
    return result.strip()
