"""
书名清洗工具：提取核心书名，去除章节号、作者信息、子标题等干扰因素。

供书名相似度比较、重复书籍分组等场景复用，与 UI 层解耦。
"""
from __future__ import annotations

import re

from src.utils.string_utils import normalize_match_text, to_simplified_text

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
#
# 设计原则：只剥离「同一卷内部用来区分章节」的标记，绝不剥离「区分不同卷册」
# 的标识。否则「狩猎上部（1-10）」和「狩猎下部（1-10）」会被压成同一个键而
# 错误合并；裸「上/中/下」还会误伤「天下」「七上」这类正常书名。
#   · 该剥：章节号（1-10）、第X章/第X回、全X章、缺X章、完结状态
#   · 保留：上部/下部、上/中/下、第一部/第二部、第一卷/第二卷、Ⅰ/Ⅱ 卷号
VOLUME_UNIT_CHARS = '卷部篇集'   # 卷册单位——不得作为章节剥离
# （卷册标识 + 数字范围）如（第二卷 32-36）：需要保留「第二卷」、剥掉数字范围。
# re.compile 只能接收替换字符串之外的参数，故用 (正则, 替换串) 元组单独处理。
_VOLUME_RANGE_RULE = (
    re.compile(r'([（(]\s*第[一二三四五六七八九十百千万\d]+[卷部篇集])\s+[\d\s\-–—－]+([）)])'),
    r'\1\2',
)
# 两链共用噪声规则：括号内「第X卷/部/篇/集 + 数字或数字范围」表示卷内章节
# 范围，不是用来区分不同卷册的书名（如「（第三卷 53-56）」指第三卷的 53~56 章）。
# 搜索链与核心键链都整段剥除，令 `【日遍诸天】（第三卷 53-56） 作者：白夜`
# 归一为 `日遍诸天`；裸 `（第三卷）` 仍走 _VOLUME_RANGE_RULE 保留卷册标识。
_VOLUME_CHAPTER_RANGE_NOISE_RE = re.compile(
    r'[（(]\s*第\s*[\d一二三四五六七八九十百千万]+\s*[卷部篇集]'
    r'\s*[\d][\d\s.\-–—－~～]*[）)]'
)
_CHAPTER_NUM = r'[\d一二三四五六七八九十百千万]+'
_CHAPTER_MARK = rf'第\s*{_CHAPTER_NUM}(?:\s*[-–—－~～]\s*{_CHAPTER_NUM})?'
# 章节标记后允许紧跟标点、括号、空白、数字或结束；不允许直接跟汉字，
# 避免把「第1章的秘密」这类以章节字样开头的正常书名误剥。
_CHAPTER_BOUNDARY = r'(?=\W|\d|$|续写版|续篇|完结版|内容简介|内容|简介|全文)'

# ── 「幕」类章节号归一 ─────────────────────────────────────
# 「第X幕 / 第X-Y幕 / 序幕」后紧跟的纯数字或数字范围是章节号（如
# 「（第一幕1-6）」「（序幕8）」），去标点后会粘在幕标记上，令同书不同章
# 得到不同核心键（笼中蝶第一幕16 / 笼中蝶第一幕712）。这里只剥数字部分、
# 保留幕标记本身作为区分 token，与 卷/部/篇 的处理一致。
# 注意：不剥其后是汉字标题的情况（如「第一幕：沉沦的开端」），那是分部名，
# 应让「第一幕」「第二幕」保持为不同键。
_ACT_NUM = r'[\d０-９]+'
_ACT_MARK = r'(?:第\s*[\d０-９一二三四五六七八九十百千万]+\s*幕|序幕)'
_ACT_TRAILING_NUM_RE = re.compile(
    rf'({_ACT_MARK})\s*[-–—－~～]?\s*{_ACT_NUM}(?:\s*[-–—－~～]\s*{_ACT_NUM})?')
# 「第X-Y幕」：数字在「幕」前，归一为「第X幕」，仅当幕号后不接汉字标题。
_ACT_RANGE_BEFORE_RE = re.compile(
    rf'第\s*({_ACT_NUM})\s*[-–—－~～]\s*{_ACT_NUM}\s*幕(?![\u4e00-\u9fff])')

CHAPTER_PATTERNS = [
    # 书名前缀 +「第X章 / 第X-Y章 + 章节标题/标签」整段都是章节信息，
    # 直接剥离，只保留书名前缀。要求第X章前已有内容，避免把
    # 「第32章 内门深似海」这种没有书名的章节标题整条删空。
    (
        re.compile(
            rf'^(.+?)\s*[（(]?\s*{_CHAPTER_MARK}\s*[章节回](?:全|完|完结)?'
            + _CHAPTER_BOUNDARY + r'.*$'
        ),
        r'\1',
    ),
    # 第X-Y章 / 第X－Y回 —— 章节范围；单个「第X章」规则覆盖不到。
    # 用后顾/前瞻确保「第X章的秘密」这类以章节字样开头的正常书名不被误剥。
    re.compile(rf'\s*{_CHAPTER_MARK}\s*[章节回](?:全|完|完结)?{_CHAPTER_BOUNDARY}'),
    # 通用卷号段：（卷 1.1-1.9）、（卷1.10）。这类只有「卷+编号」，
    # 不像「第X卷」那样携带卷册区分信息，整段视为章节/卷号噪声剥离。
    re.compile(r'\s*[（(]\s*卷\s*[\d\s.\-–—－~～]+[）)]'),
    # （序-数字）如（序-21）、（序-6）
    re.compile(r'[（(]\s*序\s*[-–—－]\s*(\d+)\s*[）)]'),
    # （数字.数字-数字.数字）如（1.1-2.155）— 子章节范围
    re.compile(r'[（(]\s*(\d+\.\d+)\s*[-–—－]\s*(\d+\.\d+)[^）)]*[）)]'),
    # 裸章节范围：1.1-3.1、1-1.5、1~9章、3-4回。书名后直接出现时也属于编号。
    re.compile(r'\s*\d+\.\d+\s*[-–—－~～]\s*\d+'),
    re.compile(r'\s*\d+\s*[-–—－~～]\s*\d+\.\d+'),
    re.compile(r'\s*\d+\s*[-–—－~～]\s*\d+\s*[章节回话]'),
    # （数字-数字+附加内容）如（1-14+番外 欣然篇之迷奸表哥）、（1-47）、(1－28)、
    # （一百——一百零九）。计数同时接受阿拉伯数字与中文数字：中文数字章节号
    # （如「（一百——一百零九）」对应「（1-99）」）此前剥不掉，令同书得到
    # 不同核心键（妻情如冰 / 一百一百零九），三入口都识别不出。
    re.compile(rf'[（(]\s*({_CHAPTER_NUM})\s*[-–—－]+\s*({_CHAPTER_NUM})[^）)]*[）)]'),
    # （100章）/（第100章）/（100回）/（100话）/（44章之后）——括号内含章级量词，
    # 既有纯数字括号规则失配；只覆盖章/回/话/节，不含卷/部/篇/集等卷册标识。
    re.compile(rf'[（(]\s*(?:第\s*)?{_CHAPTER_NUM}\s*[章节回话节](?:之后|完|完结)?\s*[）)]'),
    # （数字）单独：（36）/（三十六）/（一）/（二）——与上面的范围规则同样
    # 对称接受中文数字，覆盖「（1-35）」与「（三十六）」等同书写法。
    re.compile(rf'[（(]\s*({_CHAPTER_NUM})\s*[）)]'),
    # （Chp. 数字）/（Chapter 数字）如（Chp. 10）/（Chp 1.2-3.13）——英文章节号。
    # 「（Chp. 10）」与「（Chp. 11）」此前残留为 chp10 / chp11 两个键（《「彤」话》），
    # 与阿拉伯数字「（10）」的剥离语义一致，整段视为章节噪声剥掉。
    re.compile(r'[（(]\s*(?:chp|chapter)\.?\s*[\d.\-–—]+[^）)]*[）)]', re.I),
    # （part 数字）/（part.1-4+介绍篇）与裸 Part.1-6 / ＰＡＲＴ ２７（ba）。
    # part 与 chp/chapter 同为「章节分段」标记，但此前只识别 chp/chapter，
    # part 挡在数字前令（part 1-2）剥不掉、残留 part12/part13 异键，令同书
    # 的多个 part 分段识别不出。归一后形态：全角 PART/数字被 normalize_match_text
    # 转为小写 part / 半角数字。
    # 关键安全约束：
    #   1) part 后必须紧跟 `.`/数字，避免误伤「生日 party」（后接 y）与书名号内、
    #      后面不跟数字的裸 Part。
    #   2) 【书名直接就是 PART 27 / ＰＡＲＴ ２７（ba）】（用户书籍 14654459/14654460）
    #      里 part 就是书名主体，绝不能剥成空键。故裸 part 规则要求 part 前已有
    #      非空书名正文（书名号 `]` 后，或空格前的文字），用捕获组保留前缀；
    #      行首 part 不匹配，这类书完整保留。
    re.compile(r'[（(]\s*part\.?\s*[\d.][^）)]*[）)]', re.I),
    (re.compile(r'^(.+\])\s*part\.?\s*\d[\d.\-–—+~～]*(?:\s*[（(][^）)]*[）)])?', re.I), r'\1'),
    (re.compile(r'^(.+?)\s+part\.?\s*\d[\d.\-–—+~～]*(?:\s*[（(][^）)]*[）)])?', re.I), r'\1'),
    # `（序-4上+part.1-4+介绍篇）` 这类：part 夹在其它分部标记之间（`+part.N`），
    # 前面是 `+`/上/中/下/数字 等正文，仍是分段标记，剥掉 part 段、保留其余分部名。
    (re.compile(r'^(.+\+)part\.?\s*\d[\d.\-–—+~～]*(?:\s*[（(][^）)]*[）)])?', re.I), r'\1'),
    # 书名主体就是 PART（用户书籍 14654459/14654460）：`ＰＡＲＴ ２７（ba）`，
    # 即「PART + 全角数字章节号 + (作者)」。part 在行首、是书名本身，必须保留；
    # 只剥其后的数字章节号与紧随的作者括号。与上面「书名号后 part 是章节标记要剥」
    # 位置不同、互不冲突。捕获行首 part 作书名、剥其余，令不同章节号归一为同一键。
    (re.compile(r'^(part)\.?\s*\d[\d.\-–—+~～]*(?:\s*[（(][^）)]*[）)])?', re.I), r'\1'),
    # 第X章 / 第X回 —— 章节级单位，剥掉。
    # 注意：这里【故意不含】卷/部/篇/集。它们标识不同卷册，必须保留在书名键里，
    # 否则「第一部/第二部」「第一卷/第二卷」会被错误归为同一本书。
    re.compile(r'\s*第\s*[\d一二三四五六七八九十百千万]+\s*[章节回](?:全|完|完结)?' + _CHAPTER_BOUNDARY),
    # 上/中/下 —— 卷册标识，保留（「狩猎上」「狩猎下」应分成两组）。
    # 早期实现在此剥掉行尾裸「上/中/下」，把「天下」毁成「天」「七上」毁成「七」，
    # 且令上下部混为一组。仅剥「完结/完」这类状态标记。
    # 注意：必须排在数字范围规则之后——「11-19完」要先被剥成「11-19」→ 空，
    # 否则先剥「完」只剩数字，末尾数字规则又只吃掉一段，残留「11」。
    # 罗马数字卷号 ⅠⅡⅢ —— 经 NFKC 归一化为 i/ii/iii 后作为普通字母保留，
    # 可区分「狩猎I」「狩猎II」，故不再剥离（原全角规则在归一化后已失效）。
    # 缺章描述（须在数字范围规则之前，否则 "5-20 缺 6-8" 会先被剥掉 6-8 只剩"缺"）
    re.compile(r'\s*缺\s*\d+\s*[-–—－]?\s*\d*\s*[章节回卷话篇]?\s*$'),
    re.compile(r'\s*缺\s*\d+\s*[章节回卷话篇]?\s*$'),
    re.compile(r'\s*缺[章节回卷话篇]?\s*$'),
    # 末尾 "全X章 / 共X章 / X章完"
    re.compile(r'\s*(?:全|共)\s*\d+\s*[章节回话篇]\s*(?:完)?\s*$'),
    # 末尾数字范围（含紧贴书名的情况，如「狩猎11-19」）
    re.compile(r'\s*\d+\s*[-–—－]\s*\d+\s*$'),
    # 完结/全本/序章等 —— 状态或章节序标记；放在数字范围之后，
    # 处理「11-19完」「（全本）」「（序章）」这类组合。
    re.compile(r'\s*[（(]?\s*(?:全本|完本|全集|完结|序章|完|全)\s*[）)]?\s*$'),
    # 末尾纯数字
    re.compile(r'\s*[-–—－]?\s*\d+\s*$'),
    # 末尾空格+数字
    re.compile(r'\s+\d{1,3}\s*$'),
]


# 括号内以「番外」开头的补充段（番外篇、番外二：种驴、番外1-3、番外篇-姜浔冰 等）。
# 这类标记以「番外」而非数字开头，既有 CHAPTER_PATTERNS 的括号数字规则命不中，
# 会残留为「主书名番外二种驴」等异键，令「正文 + 番外篇」同书识别不出。
# 只剥括号里【以番外开头】的整段，主书名完整保留；括号内其它写法仍走既有规则。
_FANWAI_PAREN_RE = re.compile(r'[（(]\s*番外[^）)]*[）)]')


# 上/中/下册分册标记：只在「明确语境」下剥，令「正文 + 上册/下册/上中下合订本」
# 聚为同一核心键。三种语境均由 normalize_match_text 归一后的形态决定：
#   1) 左括号 + 分册：remove_chapter_info 末尾 rstrip 已剥掉右括号，形如 `锁情咒(上`、
#      `(上 中 下`；括号内允许空格分隔的多个分册字。
#   2) 右书名号后紧跟分册：remove_chapter_info 不剥后面的分册，形如 `[美母巧计儿好运(孕)]下`。
#   3) 分隔符 + 分册：`——` 已被归一为 `--`，形如 `上错电梯进错门--上`、`魔刀丽影 上`。
# 关键：不剥「紧连在书名正文里」的上/中/下——「犯上」「女子高中」「书中」「欲炼天下」
# 等都是完整书名，无条件剥单字会误伤约三成书名并制造跨书误并。
_VOLUME_PART_PAREN_RE = re.compile(r'[\[(]\s*(?:[上中下]\s*){1,3}$')
_VOLUME_PART_AFTER_BRACKET_RE = re.compile(r'(?<=[\])])\s*(上中下|上中|上下|中下|上|中|下)\s*$')
_VOLUME_PART_SEP_RE = re.compile(r'(?:--+|-+|\s+)(上中下|上中|上下|中下|上|中|下)\s*$')


# 书名号包裹 + 括号章节号 + 后续文字：如 `【暗夜暖情】（54-55）你看看，你看看`。
# 既有「（数字-数字）」规则只剥括号本身，括号内章节号后的「章节标题 / 标签 /
# 站点 / 原创标记」没规则可剥，会并进核心键（`暗夜暖情你看看你看看`），令同书
# 与干净书名聚不到一组。书名被【】包裹时 `【书名】` 是明确边界——其后的一切
# （章节号、章节标题、作者、标签）都是噪声，命中即整段截断只留书名号部分。
# 形态为 normalize_match_text 归一后：`【书名】`->`[书名]`、`（）`->`()`。
# 必须在 `_strip_author_suffix()` 之后应用：截断会去掉原书名里的「作者」二字，
# 若先截断再剥作者，单字「作/译」会把「作业/手作店主/完美的作品」等书名正文
# 二次误伤（实测完美的作品->完美的、手作店主的沉沦->手）。
_BRACKETED_CHAPTER_TAIL_RE = re.compile(
    r'^(\[[^\]]+\])\s*\(\s*' + _CHAPTER_NUM + r'\s*[-–—－~～]\s*'
    + _CHAPTER_NUM + r'[^)]*\)'
)

# 两链共用噪声规则：「书名（章节号）：本章标题/描述」——括号内是章节号，
# 冒号后是章节标题或正文描述，不属于书名，命中即截断只留书名前缀（如
# 「书名（11）：本章描述」 -> 「书名」）。要求括号前已有书名正文，避免把
# 纯章节标题删空；不含冒号的普通输入与裸书名中的冒号不受影响。
_CHAPTER_COLON_TAIL_NOISE_RE = re.compile(
    r'^(.+?)\s*[（(]\s*(?:'
    + _CHAPTER_NUM + r'(?:\s*[-–—－~～]\s*' + _CHAPTER_NUM + r')?'
    + r'|卷\s*[\d.\-–—－~～]+'
    + r'|第[一二三四五六七八九十百千万\d]+[卷部篇集]\s*[\d][\d\s.\-–—－~～]*'
    + r')\s*[）)]\s*[:：]'
)

# 两链共用噪声规则：显式书名号包裹的「【书名】（纯章节号/章节范围）」之后的
# 一切（章节标题、状态标签、作者、站点后缀）都是噪声，命中即整段截断只留【书名】。
# 要求括号内为纯章节信息（数字/范围/章回量词/上中下/完结等），不含任意中文说明，
# 从而保留「（上篇）」「（原作版）」「（皇家乳母篇 1-5）」等卷册/分部区分。
# 搜索链保留【】/（）原形态，核心键链 normalize_match_text 后为 []/()，两形态兼容。
_BRACKETED_CHAPTER_NOISE_TAIL_RE = re.compile(
    r'^([【\[][^】\]]+[】\]])\s*[（(]\s*(?:第\s*)?[\d０-９一二三四五六七八九十百千万]+'
    r'(?:[.\-–—－~～+＋\s]*[\d０-９一二三四五六七八九十百千万]+)*[章节回话节]?'
    r'(?:\s*(?:上中下|上中|上下|中下|上|中|下|完结|完|全|之后))*'
    r'\s*[）)].*$'
)

# 两链共用噪声规则：括号内同时含「章节数字」与「上/中/下」分册标记，
# 如（5上下）、（6上）、（28中 下）、（1-5下）、（30上）、（1上-2下）、
# （１－２３下）。这是「章节号 + 上中下分册」的合写，整段属于章节噪声，
# 搜索链与核心键链都整段剥除，使同书不同分册写法归一为同一书名。
# 裸（上）/（中）/（下）/（上中下）不含数字，仍按卷册标识保留；
# 括号内只允许数字、数字连接符、完/结与分册字，不吞任意中文说明文字。
_CHAPTER_PART_PAREN_NOISE_RE = re.compile(
    r'[（(]\s*'
    r'(?=[^）)]*[\d０-９一二三四五六七八九十百千万])'
    r'(?=[^）)]*[上中下])'
    r'[\d０-９一二三四五六七八九十百千万\s.\-–—－~～+＋上中下完结]*'
    r'[）)]'
)


# 作者 / 译者标记，按长度降序以便优先匹配「作者/译者」双字词。
# 注意：不能按此列表顺序逐个 find 并在首个命中处 break——「译者」排在「作者」
# 前时，标题「作者：X 译者：Y」会先命中后面的译者，把「作者：X」留在书名里。
_AUTHOR_MARKERS = ('译者', '作者', '作', '译')


def _strip_author_suffix(text: str) -> str:
    """截掉作者/译者标记及其后的内容，返回纯书名部分。

    保持既有行为：按 _AUTHOR_MARKERS 顺序取第一个命中的标记截断（命中位置须 > 0，
    避免切掉以「作/译」开头的书名）。唯一修正：「作者」与「译者」同时出现且作者
    在前时，改用「作者」位置截断——原实现因「译者」排在列表靠前会先命中译者，
    把「作者：X」残留进书名。单字「作/译」的优先级与识别规则完全不变。
    """
    cut = -1
    for mark in _AUTHOR_MARKERS:
        idx = text.find(mark)
        if idx > 0:
            cut = idx
            break
    if cut < 0:
        return text
    author_idx = text.find('作者')
    translator_idx = text.find('译者')
    if author_idx > 0 and translator_idx > 0 and author_idx < translator_idx:
        cut = author_idx
    return text[:cut]


def remove_chapter_info(title: str) -> str:
    """移除章节信息，返回用于比较的书名。"""
    if not title:
        return ""

    result = normalize_match_text(title.strip(), collapse_spaces=False)

    # 反复应用直到稳定：某些组合（如「第二卷 32-36」）需先剥离卷标，
    # 内部的数字范围（32-36）才暴露出来被后续规则命中；单次扫描会残留数字。
    prev = None
    for _ in range(6):
        # 两链共用噪声规则：先截断「【书名】（纯章节号）后的状态标签/作者」，
        # 再截断「（章节号）：章节标题」，随后整段剥除「（第X卷 数字范围）」，
        # 最后才走保留裸卷号的 _VOLUME_RANGE_RULE。
        result = _BRACKETED_CHAPTER_NOISE_TAIL_RE.sub(r'\1', result).strip()
        colon_tail = _CHAPTER_COLON_TAIL_NOISE_RE.match(result)
        if colon_tail:
            result = colon_tail.group(1).strip()
        result = _VOLUME_CHAPTER_RANGE_NOISE_RE.sub('', result).strip()
        # 两链共用噪声规则：整段剥除「（章节号 + 上/中/下分册）」。
        result = _CHAPTER_PART_PAREN_NOISE_RE.sub('', result).strip()
        # 卷册+数字范围：保留「（第二卷）」形式的卷册标识，剥掉数字范围
        vol_re, vol_repl = _VOLUME_RANGE_RULE
        result = vol_re.sub(vol_repl, result).strip()
        # 剥括号内以「番外」开头的补充段（正文 + 番外篇同书归一）
        result = _FANWAI_PAREN_RE.sub('', result).strip()
        for rule in CHAPTER_PATTERNS:
            if isinstance(rule, tuple):
                pattern, replacement = rule
                result = pattern.sub(replacement, result).strip()
            else:
                result = rule.sub('', result).strip()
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
    4. 去除包裹符号 《》【】「」[]（）
    5. 去掉所有标点/符号，把复合书名连成整体
    6. 只保留中英文和数字

    重要：不在任何标点处「截断」书名。
    早期实现用「标点出现在第 N 个字符之后」来猜测哪里是副标题并截断，
    但书名本身就大量包含标点（「小明，小红，小蓝的假日」、
    「末世：寄生在校花的神之宫」），截断会把整本书名毁成前缀，
    导致不同书被错误归为一组、同一本书的不同章节被拆散。
    书名中的标点统一「移除」而非「截断」，保留全部文字；
    主标题/副标题变体的合并交由 is_same_book_chapters / _same_book_keys
    的子串判断处理。

    示例:
        【小明，小红，小蓝的假日】（3） -> 小明小红小蓝的假日
        小明？小红？小蓝的假日        -> 小明小红小蓝的假日
        【我都三十五了，系统怎么才来】3-4 -> 我都三十五了系统怎么才来
        【半缘-陌上花开】（序-21）作者：修道 -> 半缘陌上花开
        一切为了繁衍-都市-爱丽丝书屋 (ALICESW.COM) -> 一切为了繁衍
        18歲房東智取眾美女房客 | 風雪文學 -> 18岁房东智取众美女房客
    """
    if not title:
        return ""

    result = normalize_match_text(title.strip(), collapse_spaces=False)

    # 先剥作者/译者后缀：否则「11-19完 译者：sunson」这类末尾章节号被作者文字
    # 挡住，行尾锚定的章节规则无法命中（与 _split_title_segments 同样处理）。
    # 用 _strip_author_suffix 取最靠前的作者/译者标记，修正作者在前时被译者抢先截断。
    result = _strip_author_suffix(result)

    # 书名号包裹 + 括号章节号 + 后续文字：截断只留书名号部分。
    # 如 `【暗夜暖情】（54-55）你看看，你看看` → `[暗夜暖情]`，否则「你看看你看看」
    # 会并进核心键、与干净书名《暗夜暖情》聚不到一组。必须在剥作者之后做：
    # 截断会去掉原书名里的「作者」二字，若先截断，单字「作/译」会把
    # 「完美的作品 / 手作店主的沉沦」等书名正文二次误伤。
    _bracketed = _BRACKETED_CHAPTER_TAIL_RE.match(result)
    if _bracketed:
        result = _bracketed.group(1)

    result = remove_chapter_info(result)
    # 剥「幕」类章节号（须在去标点前做：此时「第一幕1-6」的括号/空格尚在，
    # 可精确针对幕标记后的数字，避免误伤幕名是汉字标题的分部写法）。
    result = _ACT_TRAILING_NUM_RE.sub(r'\1', result)
    result = _ACT_RANGE_BEFORE_RE.sub(r'第\1幕', result)
    result = strip_title_suffix(result)

    # 剥上中下册分册标记（须在去括号前做：此时括号/分隔符形态尚在，能精确区分
    # 分册标记与书名正文里的上/中/下）。循环至稳定，兼容「(上 中 下)」内带空格、
    # 需多轮才能剥净的写法；三条规则只在明确语境命中，紧连书名的单字不碰。
    for _ in range(3):
        prev = result
        result = _VOLUME_PART_PAREN_RE.sub('', result).strip()
        result = _VOLUME_PART_AFTER_BRACKET_RE.sub('', result).strip()
        result = _VOLUME_PART_SEP_RE.sub('', result).strip()
        if result == prev:
            break

    # 不在任何标点处截断书名，标点会在下方统一「移除」而非「截断」。
    # 书名中的 ，。？！；：、~～— 等都是合法的组成部分，
    # 按位置猜测副标题会毁掉书名（详见函数 docstring）。

    for ch in ('【', '】', '《', '》', '「', '」', '[', ']', '（', '）', '(', ')'):
        result = result.replace(ch, '')

    result = result.rstrip('·…。.~～ ')
    result = re.sub(r'[\s.\-_·~～,，]+', '', result)
    result = re.sub(
        r'[^\u4e00-\u9fff\u3400-\u4dbf\U00020000-\U0002a6dfa-zA-Z\d]',
        '', result,
    )
    return result.strip()


def normalize_search_keyword(title: str) -> str:
    """
    生成用于「按书名搜索」的关键词：保留完整书名与内部分隔符，只剥噪声。

    与 :func:`normalize_book_title` 的区别：
    * ``normalize_book_title`` 服务于分组/去重，会在句子型标点处截断主标题、
      并剥掉全部符号，得到纯文字比较键；
    * 搜索时逗号、顿号等往往是书名本身的一部分（如「小明，小红，小蓝的假日」），
      截断会把搜索词毁掉，因此本函数**不做任何截断**，也不把标点统一成 ASCII
      （全角「，」直接变半角「,」会让站点按原书名搜不到），只做：
        1. 繁体转简体（不改标点/全半角）
        2. 剥离章节号、作者/译者后缀、站点后缀
        3. 去除包裹符号与尾部省略号、折叠多余空白

    内部分隔符（，、。？！；：- 空格等）原样保留，这样站点搜索与爬取历史
    的字符串匹配都能按原书名的分词方式命中。

    示例：
        【小明，小红，小蓝的假日】（1）作者：张三 -> 小明，小红，小蓝的假日
        小明、小红、小蓝的假日 第3章              -> 小明、小红、小蓝的假日
    """
    if not title:
        return ""

    result = to_simplified_text(str(title).strip())

    # 先剥作者/译者，避免其后的文字挡住章节规则的行尾锚定；取最靠前标记，
    # 与 normalize_book_title 同口径（修正作者在前时被译者抢先截断）。
    result = _strip_author_suffix(result)

    # 直接在原文上反复剥离章节信息，不用 remove_chapter_info
    # （后者内部会做 NFKC/标点归一化，把「，」变成半角「,」）
    prev = None
    for _ in range(6):
        # 两链共用噪声规则：「【书名】（纯章节号）后的状态标签/作者」与
        # 「（章节号）：本章标题/描述」先截断只留书名，避免噪声并进搜索词。
        result = _BRACKETED_CHAPTER_NOISE_TAIL_RE.sub(r'\1', result).strip()
        colon_tail = _CHAPTER_COLON_TAIL_NOISE_RE.match(result)
        if colon_tail:
            result = colon_tail.group(1).strip()
        # 两链共用噪声规则：卷号+章节范围整段是噪声（第三卷 53-56），
        # 先于保留卷号的 _VOLUME_RANGE_RULE 剥除。
        result = _VOLUME_CHAPTER_RANGE_NOISE_RE.sub('', result).strip()
        # 两链共用噪声规则：整段剥除「（章节号 + 上/中/下分册）」。
        result = _CHAPTER_PART_PAREN_NOISE_RE.sub('', result).strip()
        # 卷册+数字范围：保留「（第二卷）」形式的卷册标识，剥掉数字范围
        vol_re, vol_repl = _VOLUME_RANGE_RULE
        result = vol_re.sub(vol_repl, result).strip()
        for rule in CHAPTER_PATTERNS:
            if isinstance(rule, tuple):
                pattern, replacement = rule
                result = pattern.sub(replacement, result).strip()
            else:
                result = rule.sub('', result).strip()
        if result == prev:
            break
        prev = result

    result = strip_title_suffix(result)
    for ch in ('【', '】', '《', '》', '「', '」', '[', ']', '（', '）', '(', ')'):
        result = result.replace(ch, '')
    result = result.rstrip('·…。.~～ ')
    return re.sub(r'\s+', ' ', result).strip()


# ─── 精准搜索：核心书名键索引 ─────────────────────────────
# 供「合并模式分组」「T 键同类搜索」等需要按同一本书召回全部章节的场景共用，
# 与爬取管理页 T 键使用完全相同的判据：normalize_book_title 核心键相等。
# 关键差异：不再依赖 DB LIKE / 子串召回——core 已去掉标点，而 LIKE 作用于保留
# 标点的列，带标点书名（如「办公室里的权欲与诱惑：红商」）会漏召回。
# 用内存索引按已规范化的键直接取候选，既精准（键相等不误并）又不漏召回。

def build_core_index(
    records,
    title_key: str = 'novel_title',
    min_len: int = 2,
):
    """按核心书名键把记录聚合为 ``{core: [record, ...]}`` 索引。

    键为 :func:`normalize_book_title` 的结果，因此天然统一了标点、繁简、
    章节号与作者/站点后缀；同一本书的不同章节写法落在同一个键下。
    长度不足 ``min_len`` 的键（过短、易误并）不参与索引。

    Args:
        records: 可迭代的记录序列，每项为 dict（或可用 title_key 取字段）。
        title_key: 取书名的键名，默认 ``novel_title``。
        min_len: 核心键最小长度，低于此值跳过，默认 2。

    Returns:
        Dict[str, List]: 核心键 -> 记录列表（保持输入顺序）。
    """
    index = {}
    for record in records:
        if isinstance(record, dict):
            raw = record.get(title_key, '')
        else:
            raw = getattr(record, title_key, '')
        core = normalize_book_title(raw)
        if not core or len(core) < min_len:
            continue
        bucket = index.get(core)
        if bucket is None:
            index[core] = [record]
        else:
            bucket.append(record)
    return index


def find_by_core(index: dict, title: str, min_len: int = 2) -> list:
    """用与 :func:`build_core_index` 相同的规范化规则取回同一本书的全部记录。

    ``title`` 是**原始书名**（可能带章节号），会先经 :func:`normalize_book_title`
    归一后再查索引。若手上已是核心键（如分组时 ``normalize_book_title`` 的结果），
    直接用 ``index.get(core, [])``，切勿把核心键再喂进来——``normalize_book_title``
    不是幂等的（如 ``奴隶手机11823`` → ``奴隶手机``），二次归一会改变键。

    Args:
        index: :func:`build_core_index` 生成的索引。
        title: 原始书名（非核心键）。
        min_len: 核心键最小长度，过短直接返回空列表。

    Returns:
        List: 同一核心键下的记录列表（未找到返回空列表）。
    """
    if not title or not index:
        return []
    core = normalize_book_title(title)
    if not core or len(core) < min_len:
        return []
    return index.get(core, [])


def find_by_core_key(index: dict, core: str) -> list:
    """按**已规范化**的核心键直接取记录（不再二次归一化）。

    供分组流程使用：那里的 ``core`` 本就是 :func:`normalize_book_title` 的结果，
    与 :func:`build_core_index` 的键完全同源，直接查表即可。

    Args:
        index: :func:`build_core_index` 生成的索引。
        core: 已规范化的核心书名键。

    Returns:
        List: 同一核心键下的记录列表（未找到返回空列表）。
    """
    if not core or not index:
        return []
    return index.get(core, [])
