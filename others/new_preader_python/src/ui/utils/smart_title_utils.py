"""
智能标题生成工具模块

提供书籍合并时的智能标题生成功能，支持：
- 多种数字格式：阿拉伯数字、中文小写/大写、罗马数字
- 章节标记识别：序、卷、部、册、集、前传/后传、外传、番外
- 智能范围合并：自动识别章节号范围并合并
"""

import os
import re
from typing import Any, Optional, List, Tuple

from src.utils.string_utils import normalize_match_text, normalize_match_text_with_map


class SmartTitleUtils:
    """智能标题工具类 - 提供静态方法供各对话框复用"""

    # ─── 数字转换方法 ──────────────────────────────────────

    @staticmethod
    def chinese_num_to_int(chinese_num: str) -> Optional[int]:
        """
        将中文数字转换为整数

        支持：
        - 中文小写: 零一二三四五六七八九十百千万
        - 中文大写: 〇壹贰叁肆伍陆柒捌玖拾佰仟萬
        - 复合: 十二, 一百二十三, 拾贰, 仟贰佰等
        """
        chinese_lower = {
            '零': 0, '一': 1, '二': 2, '三': 3, '四': 4, '五': 5,
            '六': 6, '七': 7, '八': 8, '九': 9, '十': 10,
            '百': 100, '千': 1000, '万': 10000
        }
        chinese_upper = {
            '〇': 0, '壹': 1, '贰': 2, '叁': 3, '肆': 4, '伍': 5,
            '陆': 6, '柒': 7, '捌': 8, '玖': 9, '拾': 10,
            '佰': 100, '仟': 1000, '萬': 10000
        }

        unit_values = {
            '十': 10, '百': 100, '千': 1000, '万': 10000,
            '拾': 10, '佰': 100, '仟': 1000, '萬': 10000,
        }
        digit_values = {
            k: v for k, v in {**chinese_lower, **chinese_upper}.items()
            if k not in unit_values
        }

        # 按「数字 + 单位」逐段结算：遇到十/百/千时，当前数字必须乘以该单位，
        # 例如「一百二十」= 1*100 + 2*10 = 120（旧实现把「百」后的 2 当作
        # 个位累加成 102，再遇「十」乘 10 得到 1020）。
        total = 0      # 已结算的万位及以上
        section = 0    # 当前万以内累计
        digit = 0      # 尚未结算的数字
        for char in chinese_num:
            if char in digit_values:
                # 连续数字按十进制拼接（如「一二三」= 123、「第三八集」= 38），
                # 遇到单位时再整体结算，避免把百位后的个位误乘单位。
                digit = digit * 10 + digit_values[char]
            elif char in unit_values:
                unit = unit_values[char]
                if unit == 10000:
                    section += digit
                    total += section * 10000
                    section = 0
                    digit = 0
                else:
                    # 「十」「百」「千」前无显式数字时隐含 1（如 十二、百二）
                    section += (digit or 1) * unit
                    digit = 0
            else:
                return None

        return total + section + digit

    @staticmethod
    def roman_to_int(roman: str) -> Optional[int]:
        """
        将罗马数字转换为整数

        支持：
        - 标准罗马数字: I, II, III, IV, V, X, XII, XLIX 等
        - 大小写均可: i, ii, iii, iv 等
        """
        roman_values = {
            'I': 1, 'V': 5, 'X': 10, 'L': 50,
            'C': 100, 'D': 500, 'M': 1000,
            'i': 1, 'v': 5, 'x': 10, 'l': 50,
            'c': 100, 'd': 500, 'm': 1000
        }

        total = 0
        prev_value = 0
        for char in reversed(roman.upper()):
            if char not in roman_values:
                return None
            value = roman_values[char]
            if value < prev_value:
                total -= value
            else:
                total += value
            prev_value = value
        return total

    @staticmethod
    def extract_number_from_string(num_str: str) -> Optional[int]:
        """
        从字符串中提取数字（自动检测格式）

        支持格式（按优先级）：
        1. 阿拉伯数字: 123, 456
        2. 全角数字: ０１２, １００
        3. 中文小写: 一, 二, 十二, 一百二十三
        4. 中文大写: 壹, 贰, 叁, 拾贰
        5. 罗马数字: I, II, III, XII, XLIX
        """
        num_str = num_str.strip()
        if not num_str:
            return None

        # 尝试阿拉伯数字
        try:
            return int(num_str)
        except ValueError:
            pass

        # 尝试全角数字：转半角后再解析
        fullwidth_map = str.maketrans('０１２３４５６７８９', '0123456789')
        converted = num_str.translate(fullwidth_map)
        if converted != num_str and converted.isdigit():
            try:
                return int(converted)
            except ValueError:
                pass

        # 尝试中文数字（大小写）
        chinese_result = SmartTitleUtils.chinese_num_to_int(num_str)
        if chinese_result is not None:
            return chinese_result

        # 尝试罗马数字
        roman_result = SmartTitleUtils.roman_to_int(num_str)
        if roman_result is not None:
            return roman_result

        return None

    # ─── 章节信息提取 ──────────────────────────────────────

    @staticmethod
    def _get_regex_patterns():
        """获取正则表达式模式组件（内部使用）"""
        arabic_num = r'\d+'  # 阿拉伯数字: 123
        fullwidth_num = r'[０-９]+'  # 全角数字: ０１２３
        chinese_lower_num = r'[零一二三四五六七八九十百千万]+'
        chinese_upper_num = r'[〇壹贰叁肆伍陆柒捌玖拾佰仟萬]+'
        chinese_num = f'(?:{chinese_lower_num}|{chinese_upper_num})'  # 中文数字
        roman_num = (
            r'(?:X{0,3}(?:IX|IV|V?I{0,3})|'
            r'L?X{0,3}(?:IX|IV|V?I{0,3})|'
            r'C(?:M|CD|D?C{0,3})|(?:CM|CD)?D?C{0,3})'
            r'(?:M{0,3})?'
        )  # 罗马数字
        any_num = f'(?:{arabic_num}|{fullwidth_num}|{chinese_num}|{roman_num})'  # 任意数字格式

        # 简繁混用：同一套书的标题可能写「后传/後傳」「册/冊」，两种都要认
        chapter_markers = r'(?:序|前传|前傳|后传|後傳|外传|外傳|番外)'
        volume_markers = r'(?:第' + any_num + r'[卷部册冊集]|[卷部册冊集])'
        all_markers = f'(?:{chapter_markers}|{volume_markers})'

        return any_num, all_markers

    # 数字后缀字符（数字后的 上/下/中 等标记）
    _NUM_SUFFIX_CHARS = set('上下中前後后内外終终完正續续附增補补篇回章集卷冊册部')

    # 分册/顺序标记的自然阅读序（合并模式排序专用，不改变章节范围合并语义）
    # 序 → 前 → 上 → 中 → 下 → 终 → 完；normalize_match_text 已把 終 归一为 终。
    _PART_ORDER = {'序': 0, '前': 1, '上': 2, '中': 3, '下': 4, '终': 5, '完': 6}

    @staticmethod
    def _parse_numeric(s: str):
        """解析数字字符串为整数或浮点（支持阿拉伯、全角、小数）"""
        if not s:
            return None
        fullwidth_map = str.maketrans('０１２３４５６７８９', '0123456789')
        s2 = s.translate(fullwidth_map).replace('．', '.')
        try:
            if '.' in s2:
                return float(s2)
            return int(s2)
        except ValueError:
            # 退化处理 7.5.2 这类多余小数点的编号：取首个可解析前缀（如 7.5）
            m = re.match(r'\d+(?:\.\d+)?', s2)
            if m:
                try:
                    return float(m.group(0))
                except ValueError:
                    return None
            return None

    @staticmethod
    def _parse_chapter_number(s: str):
        """
        将章节数字字符串解析为可比较的"版本元组"，如 '26.7' -> (26, 7)、'5' -> (5,)。

        小数章节按 '.' 拆分为整数段做字典序比较，保证章节语义正确
        （26.12 在 26.7 之后，而非被浮点误判为 26.12 < 26.70）。
        解析失败返回 None。
        """
        if not s:
            return None
        s = s.strip()
        if '.' in s:
            parts = s.split('.')
            try:
                return tuple(int(p) for p in parts)
            except ValueError:
                return None
        fullwidth_map = str.maketrans('０１２３４５６７８９', '0123456789')
        s2 = s.replace('．', '.').translate(fullwidth_map)
        try:
            return (int(s2),)
        except ValueError:
            try:
                return (int(float(s2)),)
            except ValueError:
                return None

    @staticmethod
    def _extract_volume_from_prefix(prefix: str):
        """
        若前缀末尾含有 第X卷 / X卷 / 卷X 形式的卷（部/册/集）标记，
        返回 (卷号, 截断位置)；否则返回 None。

        截断位置用于把该卷标记从书名前缀中剥离（如 【书名】第二卷 → 【书名】）。
        """
        if not prefix:
            return None
        num_atom = (r'(?:\d+|[０-９]+|'
                    r'[零一二三四五六七八九十百千万〇壹贰叁肆伍陆柒捌玖拾佰仟萬]+|'
                    r'[IVXLCDMivxlcdm]+)')
        vol_marker = r'(?:卷|部|册|集)'
        # 第X卷 / X卷（如 第二卷、2卷）
        m = re.search(r'(?:第\s*)?(' + num_atom + r')\s*' + vol_marker + r'\s*$', prefix)
        if m:
            v = SmartTitleUtils.extract_number_from_string(m.group(1))
            if v is not None:
                return (v, m.start())
        # 卷X（如 卷二）
        m = re.search(r'' + vol_marker + r'\s*(' + num_atom + r')\s*$', prefix)
        if m:
            v = SmartTitleUtils.extract_number_from_string(m.group(1))
            if v is not None:
                return (v, m.start())
        return None

    @staticmethod
    def _fold_volume_into_number(res):
        """
        若数字前的文字标记（marker）末尾含 第X卷 / X卷 / 卷X（卷/部/册/集），
        将其作为"卷前缀"前置到章节号，并把该标记从 marker 中剥离。例如：
          (start=(24,), end=(24,), marker='第三卷')
              -> (start=(3,24), end=(3,24), marker='')
        这样括号内"（第三卷 24）"与"（0.0-3.23）"可统一为"卷.章"元组正确合并。
        """
        marker = res[2]
        if not marker:
            return res
        vol = SmartTitleUtils._extract_volume_from_prefix(marker)
        if vol is None:
            return res
        v, v_start = vol
        cleaned = marker[:v_start].rstrip()
        new_start = (v,) + (res[0] if isinstance(res[0], tuple) else (res[0],))
        new_end = (v,) + (res[1] if isinstance(res[1], tuple) else (res[1],))
        return (new_start, new_end, cleaned, res[3], res[4], res[5])

    @staticmethod
    def _extract_bracket_extra(inner: str, trailing_segs: list) -> str:
        """
        提取括号内主数字范围之后的"附加信息"，合并时予以保留，例如：
          '1-9缺3'      -> '缺3'
          '1-9番外'      -> '番外'
          '1-9+番外'     -> '+番外'
          '1-9+番外1-5'  -> '+番外1-5'

        Args:
            inner: 主数字片段（已 strip）
            trailing_segs: '+' 分割后、主片段之后的其余片段（如 ['番外']、['番外1-5']）
        """
        extra = ''
        # 主数字范围之后的附加信息：缺XX / 番外（及其带编号形式）。
        # 注意 inner 为原始片段（可能含 缺/番外），整串搜索以覆盖被 _parse_inner_chapter
        # 按"缺"截断前的部分。
        num = r'[\d０-９一二三四五六七八九十百千万零]+'
        m = re.search(
            r'(?:缺\s*' + num + r'(?:\s*[－~\-–—]\s*' + num + r')?'
            r'(?:\s*[、，,]\s*' + num + r'(?:\s*[－~\-–—]\s*' + num + r')?)*'
            r'|番外\s*(?:' + num + r')?'
            r'(?:\s*[－~\-–—]\s*' + num + r')?)',
            inner)
        if m:
            extra += m.group(0).strip()
        for seg in trailing_segs:
            seg = seg.strip()
            if seg:
                extra += '+' + seg
        return extra

    @staticmethod
    def _parse_missing_chapters(extra: str) -> set:
        """
        解析"缺XX"附加串中的缺失章节号集合。
        支持 "缺84"、"缺4、7-8"、"缺 5、7、8" 等形式（含中文数字）。
        """
        nums = set()
        if not extra:
            return nums
        body = extra[1:] if extra.startswith('缺') else extra
        num_atom = r'[\d０-９一二三四五六七八九十百千万零]+'
        for m in re.finditer(
                r'(' + num_atom + r')(?:\s*[－~\-–—]\s*(' + num_atom + r'))?', body):
            a = SmartTitleUtils.extract_number_from_string(m.group(1))
            if a is None:
                continue
            b = SmartTitleUtils.extract_number_from_string(m.group(2)) if m.group(2) else None
            if b is not None and b >= a:
                nums.update(range(a, b + 1))
            else:
                nums.add(a)
        return nums

    @staticmethod
    def _format_missing_chapters(nums) -> str:
        """把缺失章节号集合格式化为 "缺4、7-8" 形式（连续章节合并为区间），空集返回 ''"""
        if not nums:
            return ''
        ordered = sorted(nums)
        groups = []
        g_start = g_end = ordered[0]
        for n in ordered[1:]:
            if n == g_end + 1:
                g_end = n
            else:
                groups.append((g_start, g_end))
                g_start = g_end = n
        groups.append((g_start, g_end))
        return '缺' + '、'.join(
            str(a) if a == b else f"{a}-{b}" for a, b in groups)

    @staticmethod
    def _parse_inner_chapter(inner: str):
        """
        解析括号内的内容。

        Returns:
            (start, end, marker, start_suffix, end_suffix, is_text_marker) 或 None
            - marker: 数字前的文字标记（如 序、重置版、第二卷第三章）
            - start_suffix/end_suffix: 数字后的后缀（上/下/中）
            - is_text_marker: True 表示纯标记模式（上/下/中篇等，无数字）
        """
        inner = inner.strip()
        if not inner:
            return None
        # "缺" 表示缺失章节（如 缺3 / 缺3-5）；其后的数字不属于主范围，
        # 交由 _extract_bracket_extra 作为附加信息保留，避免被当成范围末端。
        inner = inner.split('缺')[0]

        # 1. 纯标记模式：整串都是标记字符（上/下/中篇/完结篇）
        if inner and all(c in SmartTitleUtils._NUM_SUFFIX_CHARS for c in inner):
            return (0, 0, inner, '', '', True)

        # 2. 阿拉伯/全角数字（含小数）
        digit_re = r'(\d+(?:\.\d+|．\d+)*|[０-９]+(?:\.[０-９]+|．[０-９]+)*)'
        digits = list(re.finditer(digit_re, inner))
        if digits:
            first = digits[0]
            last = digits[-1]
            marker = inner[:first.start()].strip()
            num_strs = [d.group(0) for d in digits]
            nums = [SmartTitleUtils._parse_chapter_number(s) for s in num_strs]
            nums = [n if n is not None else (0,) for n in nums]
            if len(num_strs) >= 2:
                end_suffix = inner[last.end():].strip()
                end_suffix = ''.join(c for c in end_suffix if c in SmartTitleUtils._NUM_SUFFIX_CHARS)
                start_suffix = inner[first.end():digits[1].start()].strip() if len(digits) >= 2 else ''
                start_suffix = ''.join(c for c in start_suffix if c in SmartTitleUtils._NUM_SUFFIX_CHARS)
                res = (nums[0], nums[-1], marker, start_suffix, end_suffix, False)
            else:
                end_suffix = inner[first.end():].strip()
                end_suffix = ''.join(c for c in end_suffix if c in SmartTitleUtils._NUM_SUFFIX_CHARS)
                res = (nums[0], nums[0], marker, '', end_suffix, False)
            # 清理 "第X章/回/节" 这类纯章节框定（仅保留数字）
            if res[2] == '第' and res[4] in ('章', '回', '节', '集', '篇', '部', '册'):
                res = (res[0], res[1], '', res[3], '', res[5])
            # 括号内文字标记末尾含 卷/部/册/集 时，折叠为章节号前缀（如 （第三卷 24）→ (3,24)）
            res = SmartTitleUtils._fold_volume_into_number(res)
            return res

        # 3. 中文数字（第六章、十二 等）
        cn_re = r'([零一二三四五六七八九十百千万〇壹贰叁肆伍陆柒捌玖拾佰仟萬]+)'
        cn = list(re.finditer(cn_re, inner))
        if cn:
            first = cn[0]
            last = cn[-1]
            marker = inner[:first.start()].strip()
            nums = [SmartTitleUtils.chinese_num_to_int(c.group(0)) for c in cn]
            nums = [(n,) if n is not None else (0,) for n in nums]
            end_suffix = inner[last.end():].strip()
            end_suffix = ''.join(c for c in end_suffix if c in SmartTitleUtils._NUM_SUFFIX_CHARS)
            if len(cn) >= 2:
                start_suffix = inner[first.end():cn[1].start()].strip()
                start_suffix = ''.join(c for c in start_suffix if c in SmartTitleUtils._NUM_SUFFIX_CHARS)
                res = (nums[0], nums[-1], marker, start_suffix, end_suffix, False)
            else:
                res = (nums[0], nums[0], marker, '', end_suffix, False)
            if res[2] == '第' and res[4] in ('章', '回', '节', '集', '篇', '部', '册'):
                res = (res[0], res[1], '', res[3], '', res[5])
            # 括号内文字标记末尾含 卷/部/册/集 时，折叠为章节号前缀（如 （第三卷 24）→ (3,24)）
            res = SmartTitleUtils._fold_volume_into_number(res)
            return res

        # 4. 纯罗马数字
        rm = list(re.finditer(r'([IVXLCDMivxlcdm]+)', inner))
        if rm and all(c in 'IVXLCDMivxlcdm' for c in inner.replace(' ', '')):
            nums = [SmartTitleUtils.roman_to_int(c.group(0)) for c in rm]
            nums = [(n,) if n is not None else (0,) for n in nums]
            if len(nums) >= 2:
                return (nums[0], nums[-1], '', '', '', False)
            return (nums[0], nums[0], '', '', '', False)

        return None

    @staticmethod
    def extract_chapter_info(title: str) -> Optional[Tuple]:
        """
        从标题中提取章节信息。

        Returns 10 元组 或 None:
            (start, end, prefix, suffix, chapter_prefix, has_parens, end_suffix, start_suffix, inner_text, bracket_extra)
            - start/end: 数字（整数或浮点）；纯标记模式时为 -1
            - prefix: 书名前缀（不含章节信息）
            - suffix: 后缀（作者/补充信息）
            - chapter_prefix: 章节文字标记（如"序"、"重置版"）
            - has_parens: 是否括号包裹
            - end_suffix/start_suffix: 数字后/前的后缀（上/下/中）
            - inner_text: 括号内原文（用于小数合并）
        """
        if not title or not title.strip():
            return None
        title = title.strip()

        # ── 1. 有括号格式 ──
        # 支持全部常见括号：() （） [] 【】 《》 「」 『』
        # 【】《》「」『』 视为"包裹型书名括号"，（）[] 视为"内容括号"。
        # 章节信息只从"内容括号"或"内部含明确数字范围"的包裹括号中提取，
        # 避免把 【2012年9月21日枪挑日本女孩】 这类书名/日期误判为章节。
        OPEN_WRAP = '【《「『'
        CLOSE_WRAP = '】》」』'
        bracket_re = r'[\(（\[【《「『]([^\(\)（）\[\]【】》《「」『]*)[\)）\]】》」』]'
        bracket_matches = list(re.finditer(bracket_re, title))
        if bracket_matches:
            # 强章节信号：明确的数字范围（分隔符连接两数字）或小数编号
            def _is_strong_chapter(inner: str) -> bool:
                return bool(re.search(
                    r'[0-9０-９]+(?:\.[0-9０-９]+)?\s*[-–—~－]\s*[0-9０-９]+', inner)) \
                    or bool(re.search(r'[0-9０-９]+\.[0-9０-９]+', inner))

            def _bracket_is_chapter(inner: str, is_wrap: bool) -> bool:
                # 任意可解析数字（阿拉伯/全角/中文/罗马）或纯标记（上/下/章…）即视为潜在章节
                any_digit = re.search(
                    r'[0-9０-９零一二三四五六七八九十百千万〇壹贰叁肆伍陆柒捌玖拾佰仟萬'
                    r'IVXLCDMivxlcdm]', inner)
                is_pure_marker = bool(inner) and all(
                    c in SmartTitleUtils._NUM_SUFFIX_CHARS for c in inner)
                if not any_digit and not is_pure_marker:
                    return False
                # 强章节信号（明确范围/小数）：直接确认为章节括号，
                # 优先于含标签文字的括号（如 （bg，弯掰直，1v2））。
                if _is_strong_chapter(inner):
                    return True
                if is_wrap:
                    # 包裹型书名括号：纯标记直接接受；含数字时须为"明确范围/小数"，
                    # 且去掉数字/分隔符/章节标记后不得残留书名中文字
                    # （排除 【书名1-5】、【2012年9月21日…】 等）。
                    if not is_pure_marker:
                        if not re.search(r'[0-9０-９][\d.０-９.]*\s*[-–—~－]\s*[0-9０-９]', inner) \
                                and not re.search(r'[0-9０-９]+\.[0-9０-９]+', inner):
                            leftover = re.sub(
                                r'[0-9０-９.\-–—~－\s第序卷部册章回集上下中前后内外终完]', '', inner)
                            if re.search(r'[\u4e00-\u9fff]', leftover):
                                return False
                    return True
                # 内容括号（非包裹）弱信号：去掉数字/分隔符/标记/标点后若残留中文或字母，
                # 说明是标签/描述括号（如 （bg，弯掰直，1v2）），而非章节范围，应排除。
                leftover = re.sub(
                    r'[0-9０-９零一二三四五六七八九十百千万〇壹贰叁肆伍陆柒捌玖拾佰仟萬'
                    r'IVXLCDMivxlcdm.\-–—~－\s，,、第序卷部册章回集上下中前后内外终完]', '', inner)
                if re.search(r'[\u4e00-\u9fff]', leftover) or re.search(r'[a-zA-Z]', leftover):
                    return False
                return True

            cand = None
            for bm in bracket_matches:
                g = bm.group(1)
                is_wrap = bm.group(0)[0] in OPEN_WRAP
                if _bracket_is_chapter(g, is_wrap):
                    cand = bm
                    break
            if cand is not None:
                bracket_match = cand
                inner_raw = bracket_match.group(1)
                # 以 +/＋ 分段：取"含数字"的片段作为主章节范围，
                # 其后的片段（如 +番外 / +番外1-5）作为附加信息保留。
                segs = re.split(r'[+＋]', inner_raw)
                numeric_segs = [s for s in segs if re.search(r'[0-9０-９]', s)]
                chosen = numeric_segs[0] if numeric_segs else segs[0]
                inner = chosen.strip()
                chosen_idx = segs.index(chosen)
                trailing_segs = segs[chosen_idx + 1:]
                prefix = title[:bracket_match.start()].rstrip()
                suffix = title[bracket_match.end():].lstrip()
                parsed = SmartTitleUtils._parse_inner_chapter(inner.strip())
                if parsed is not None:
                    start, end, marker, start_suffix, end_suffix, is_text_marker = parsed
                    if is_text_marker:
                        # 用 -1 标记纯标记模式（与数字 0 区分）
                        return (-1, -1, prefix, suffix, marker, True, '', '', inner, '')
                    # ── 括号前的卷/部/册/集标记（如 【书名】第二卷（240-242））──
                    # 将卷号作为"体积前缀"前置到章节号，使跨卷合并正确：
                    #   （1.1-2.239）+ 第二卷（240-242） → 1.1-2.242
                    # 若括号内已是"卷.章"小数形式（含 '.'），说明卷号已内嵌，跳过避免重复。
                    if '.' not in inner:
                        vol = SmartTitleUtils._extract_volume_from_prefix(prefix)
                        if vol is not None:
                            prefix = prefix[:vol[1]].rstrip()
                            start = (vol[0],) + (start if isinstance(start, tuple) else (start,))
                            end = (vol[0],) + (end if isinstance(end, tuple) else (end,))
                    # ── 括号内附加信息（缺XX / 番外 / +番外...）──
                    # 合并时保留在范围之后，如 （1-9缺3）+（10-15）→ （1-15缺3）
                    extra = SmartTitleUtils._extract_bracket_extra(inner, trailing_segs)
                    # 避免 番外 等同时被 end_suffix 捕获造成重复
                    if extra and end_suffix.startswith(extra):
                        end_suffix = end_suffix[len(extra):]
                    return (start, end, prefix, suffix, marker, True, end_suffix, start_suffix, inner, extra)
            # 无章节括号时，交给下面的无括号分支处理

        # ── 2. 无括号格式（如 书名 1-20 / 书名1~8 / 【书名】１-１４）──
        # 锚点：中文、闭合包裹符、空白，或前缀连字符（-1-8 形式）；
        # 数字支持半角/全角；分隔符支持 - – — ~ －。
        num_re = r'[0-9０-９]+(?:\.[0-9０-９]+|．[0-9０-９]+)*'
        # 使用反向预查，使锚点字符不被"吃掉"，从而保留完整前缀（如 【安全词】1-10 的 】）。
        # 锚点：中文、各闭合包裹符（】」』》）、内容括号闭合（）)]）、空白，
        # 以及前缀连字符/波浪号/破折号（- － ~ ～ — –，兼容 "X——1-8"、"X~1-6" 等）。
        anchor = r'(?<=[\u4e00-\u9fff】」』》\]）)\s\-－~～—–])'

        # ── 2a. #N / #N-M 形式（如「书名 #6 作者：X」「书名#6-10」）──
        # 站点单章文件常用 # 引出章号；要求 # 前为空白或闭合书名括号，
        # 避免把紧贴中文的话题/标签（如 标签#6热门）误判成章节。
        hm = re.search(
            r'(?<=[\s】」』》\]）)])\s*#\s*('
            + num_re + r')(?:\s*[-–—~－]\s*(' + num_re + r'))?'
            r'(?![\d０-９年月日号])',
            title)
        if hm:
            s = SmartTitleUtils._parse_chapter_number(hm.group(1))
            e = SmartTitleUtils._parse_chapter_number(hm.group(2)) if hm.group(2) else s
            if s is not None and e is not None:
                inner = f"{hm.group(1)}-{hm.group(2)}" if hm.group(2) else hm.group(1)
                return (s, e, title[:hm.start()].rstrip(), title[hm.end():].lstrip(),
                        '', False, '', '', inner, '')

        # ── 2b. 第X卷/部/册/集/章/回/节 形式（无括号，支持中文/罗马/阿拉伯数字）──
        # 例：【书名】第一卷 作者：X → (1, 1, 【书名】, 作者：X, '', True, 卷, '', 一)
        # 量词后若紧跟数字（如 "第1卷1-3"）则不匹配，避免与下方范围解析冲突。
        num_atom = r'(?:\d+|[０-９]+|[零一二三四五六七八九十百千万〇壹贰叁肆伍陆柒捌玖拾佰仟萬]+|[IVXLCDMivxlcdm]+)'
        vol_marker = r'[卷部册集章回节]'
        vm = re.search(r'第\s*(' + num_atom + r')\s*[-–—~－]\s*(' + num_atom + r')\s*(' + vol_marker + r')(?!\d)', title)
        if vm:
            s = SmartTitleUtils.extract_number_from_string(vm.group(1)) or 0
            e = SmartTitleUtils.extract_number_from_string(vm.group(2)) or 0
            prefix = title[:vm.start()].rstrip()
            suffix = title[vm.end():].lstrip()
            return (s, e, prefix, suffix, '', True, vm.group(3), '', f"{vm.group(1)}-{vm.group(2)}", '')
        vm = re.search(r'第\s*(' + num_atom + r')\s*(' + vol_marker + r')\s*([上下中前后]?)(?!\d)', title)
        if vm:
            s = SmartTitleUtils.extract_number_from_string(vm.group(1)) or 0
            prefix = title[:vm.start()].rstrip()
            suffix = title[vm.end():].lstrip()
            return (s, s, prefix, suffix, '', True, vm.group(2), vm.group(3), vm.group(1), '')

        # ── 2c. 《书名》N卷MM NN / N卷MM（阿拉伯卷号紧贴书名，空格分隔章节号）──
        # 例：禁忌书屋_《冒牌大英雄》6卷01 02 → (6,1)-(6,2)，书名前缀完整保留。
        # 必须在下方通用单数字匹配之前处理，否则卷号会被误当章节号、
        # "卷01 02" 残留成后缀。
        # 只认"空格分隔的章节号"这一类（HEAD 会把 "卷MM NN" 整段当后缀），
        # 不碰 `N卷MM-NN` / `第X卷MM-NN`（HEAD 已按普通范围解析，输出须保持不变）。
        # 末尾负向预查避免 `1卷1-3` 被截成 `1卷1` + `-3`。
        vc = re.search(
            r'(?:第\s*)?([0-9０-９]+|[终終])\s*卷[ \t　]*'
            r'([0-9０-９]+(?:[ \t　]+[0-9０-９]+)*)'
            r'(?![0-9０-９\-–—~－])',
            title)
        if vc:
            vol_token = vc.group(1)
            is_final = vol_token in ('终', '終')
            vol = None if is_final else SmartTitleUtils.extract_number_from_string(vol_token)
            chap_strs = vc.group(2).split()
            chaps = [SmartTitleUtils.extract_number_from_string(c) for c in chap_strs]
            if (is_final or vol is not None) and chaps and all(c is not None for c in chaps):
                prefix = title[:vc.start()].rstrip()
                suffix = title[vc.end():].lstrip()
                if is_final:
                    # 终卷用整数章节号，卷标作为 marker 交给范围生成器渲染
                    # （如 "终卷01 02" → "（终卷 1-2）"，不产生 "终卷98.1" 假卷号）。
                    return (chaps[0], chaps[-1], prefix, suffix, '终卷', False,
                            '', '', vc.group(0).strip(), '')
                return ((vol, chaps[0]), (vol, chaps[-1]), prefix, suffix,
                        '', False, '', '', vc.group(0).strip(), '')

        for pat in (
            anchor + r'\s*(' + num_re + r')\s*[-–—~－]\s*(' + num_re + r')',
            anchor + r'\s*(' + num_re + r')',
        ):
            m = re.search(pat, title)
            if m:
                # 仅取首个 "数字-数字" 片段（忽略后续 +番外 等附加章节）
                raw = m.group(0)
                rng = re.split(r'[+＋]', raw, maxsplit=1)[0]
                rm = re.search(r'(' + num_re + r')(?:\s*[-–—~－]\s*(' + num_re + r'))?', rng)
                if not rm:
                    continue
                prefix = title[:m.start()].rstrip()
                suffix = title[m.end():].lstrip()
                if rm.group(2):
                    s = SmartTitleUtils._parse_chapter_number(rm.group(1))
                    e = SmartTitleUtils._parse_chapter_number(rm.group(2))
                    return (s, e, prefix, suffix, '', False, '', '', f"{rm.group(1)}-{rm.group(2)}", '')
                else:
                    # 单数字：避免把 2012年9月21日 中的"年9月/月21日"误判为章节
                    after = title[m.end():m.end() + 1]
                    if after and after in '年月日号':
                        continue
                    s = SmartTitleUtils._parse_chapter_number(rm.group(1))
                    return (s, s, prefix, suffix, '', False, '', '', rm.group(1), '')

        return None

    @staticmethod
    def _looks_like_number(s: str) -> bool:
        """判断字符串是否看起来像数字（阿拉伯/中文/罗马/全角）"""
        if not s:
            return False
        s = s.strip()
        if s.isdigit():
            return True
        fullwidth_map = str.maketrans('０１２３４５６７８９', '0123456789')
        if s.translate(fullwidth_map).isdigit():
            return True
        chinese_chars = set('零一二三四五六七八九十百千万〇壹贰叁肆伍陆柒捌玖拾佰仟萬')
        if all(c in chinese_chars for c in s):
            return True
        roman_chars = set('IVXLCDMivxlcdm')
        if all(c in roman_chars for c in s):
            return True
        return False

    # ─── 智能标题生成 ──────────────────────────────────────

    @staticmethod
    def generate_smart_title(titles: List[str]) -> Optional[str]:
        """
        从多个书籍标题智能生成合并标题。

        分层策略：
        - 最佳：能提取章节信息 → 生成带范围的智能标题（如 "ABC 1-6"）
        - 中等：无法提取章节号但有公共前缀 → 用公共前缀作为标题
        - 兜底：完全无规律 → 返回 None

        示例：
        - ABC（序-3）+ ABC（4-6）→ ABC（序-6）
        - A 第1卷1-3 + A 第1卷4-6 → A 第1卷1-6
        - 书名A + 书名A + 书名A → 书名A

        Args:
            titles: 书籍标题列表（至少2个）

        Returns:
            生成的智能标题字符串，或 None（完全无法生成时）
        """
        if len(titles) < 2:
            return None

        # ── 第一层尝试：提取章节信息生成带范围的标题 ──
        chapter_infos = []
        for title in titles:
            info = SmartTitleUtils.extract_chapter_info(title)
            if info:
                chapter_infos.append(info)

        # 至少2个能提取到章节信息时，使用完整的智能标题逻辑
        if len(chapter_infos) >= 2:
            return SmartTitleUtils._generate_title_with_chapter_info(chapter_infos)

        # ── 第二层尝试：找公共前缀（无需章节信息） ──
        return SmartTitleUtils._generate_title_from_common_prefix(titles)

    @staticmethod
    def _num_to_str(v):
        """数值转显示字符串（浮点去掉多余的 .0；元组按版本号还原，如 (26,12)->'26.12'）"""
        if isinstance(v, tuple):
            return '.'.join(str(x) for x in v)
        if isinstance(v, float):
            if v == int(v):
                return str(int(v))
            return str(v)
        return str(v)

    @staticmethod
    def _chapter_num_key(v):
        """把 start/end 规整为可比较的 (卷, 章) 元组。

        extract_chapter_info 返回的章节号可能是 int（无卷标），也可能是
        元组 (卷, 章)（带卷标前缀）。同一批书籍里二者可能混存，统一为
        可比较元组后再排序/取最大值，避免 int 与 tuple 混合比较报错。
        """
        if v == -1:
            return (0, 0)
        if isinstance(v, tuple):
            return v if len(v) >= 2 else (0, v[0])
        return (0, v)

    @staticmethod
    def _pure_marker_text(title: str) -> str:
        """
        识别「纯分册标记括号」（如（序）（序章）（前）（上）（中）（下）（终）（完））。

        仅供排序使用，不改动 extract_chapter_info / generate_smart_title：
        部分书名号后的纯标记括号（如「【书名】（序章）」）在既有解析里不被视为
        章节，排序时仍需按序/前/上中下/终完归位，而不是按书名码点乱排。
        """
        low = normalize_match_text(title or '', collapse_spaces=False)
        for m in re.finditer(r'[(（]([^()（）]*)[)）]', low):
            inner = re.sub(r'[+＋·、，,\s\-–—~－]', '', m.group(1))
            if not inner:
                continue
            if all(c in SmartTitleUtils._PART_ORDER or c in SmartTitleUtils._NUM_SUFFIX_CHARS
                   for c in inner) and any(c in SmartTitleUtils._PART_ORDER for c in inner):
                return inner
        return ''

    @staticmethod
    def _chapter_part_rank(title: str) -> Tuple[int, ...]:
        """
        提取章节中的「序/前/上/中/下/终/完」分册顺序键，供同卷同章节号排序。

        按自然阅读序输出标记序号元组：序=(0,) < 前=(1,) < 上=(2,) < 中=(3,) <
        下=(4,) < 终=(5,) < 完=(6,)。复合标记「上下」=(2, 4)、
        「上中下」=(2, 3, 4)、「下完」=(4, 6)；无分册字返回 (-1,)，
        排在带分册字之前；无法解析返回 (9,)。
        """
        info = SmartTitleUtils.extract_chapter_info(title)
        if not info:
            text = SmartTitleUtils._pure_marker_text(title)
            if not text:
                return (9,)
        elif info[0] == -1:
            text = info[4] or ''
        else:
            text = (info[7] or '') + (info[4] or '') + (info[6] or '')
        ranks = tuple(
            SmartTitleUtils._PART_ORDER[c]
            for c in sorted(
                (ch for ch in text if ch in SmartTitleUtils._PART_ORDER),
                key=lambda ch: SmartTitleUtils._PART_ORDER[ch],
            )
        )
        return ranks if ranks else (-1,)

    @staticmethod
    def _volume_chapter_key(title: str) -> Tuple[float, float]:
        """
        为排序提取「卷序 + 真实章节号」两级键，使同一书名下
        「序/前 → 普通卷 → 第二卷 → 同人续 → 终卷 → 番外」按人类阅读顺序升序，
        且每卷内按真实章节号升序。

        这是 sort_books_by_chapter 专用的排序增强，不改动 extract_chapter_info
        的标题生成/范围合并语义。解决如下形式解析错乱：
          - （第二卷）(17) ：卷号被正确识别为卷序 2，括号里的 17 作为真实章节号
          - （同人续 26完）：「同人续」识别为续作卷序（排在普通卷/第二卷之后）
          - （序-7下完）/（前1-3）：序/前缀排在所有数字卷之前
          - （1-11上+番外1-2）：+ 之后的附加段不触发番外卷序
          - （1-0017）：取起始章节号 1

        Returns:
            (volume_order, chapter) 元组，均为可比较数值。
        """
        vol = 1.0  # 默认第一卷（无卷标）
        # 卷序只看归一后的文本；原书名字串不改动
        low = normalize_match_text(title or '', collapse_spaces=False)

        # 章节括号内 + 之后的附加段（如（1-11上+番外1-2）、（1-9下+续写））
        # 是主章节范围的补充标签，不代表独立番外/续作卷；剥掉后再判卷序，
        # 避免同书主章节被误排到 vol=99/90 之后造成上中下乱排。
        low_ctx = re.sub(
            r'([(（])([^()（）]*)([)）])',
            lambda m: m.group(1) + re.split(r'[+＋]', m.group(2))[0] + m.group(3),
            low,
        )
        bm = re.search(r'[\(（]([^()（）]*)[\)）]', low_ctx)
        main = re.split(r'[+＋]', bm.group(1))[0] if bm else ''

        # ── 1. 标准卷标：第N卷 / N卷 / 卷N（支持阿拉伯/中文数字）──
        num_atom = (r'[0-9０-９]+|'
                    r'[零一二三四五六七八九十百千万〇壹贰叁肆伍陆柒捌玖拾佰仟萬]+')
        m = re.search(r'第\s*(' + num_atom + r')\s*卷', low_ctx)
        if not m:
            m = re.search(r'(' + num_atom + r')\s*卷(?!\S)', low_ctx)
        if not m:
            m = re.search(r'卷\s*(' + num_atom + r')', low_ctx)
        if m:
            v = SmartTitleUtils.extract_number_from_string(m.group(1))
            if v is not None:
                vol = float(v)

        # ── 2. 序 / 前（章节括号内前缀）：排在所有数字卷之前 ──
        if re.match(r'^\s*[序前]', main):
            vol = 0.0

        # ── 3. 续作 / 同人续：排在所有标准卷之后 ──
        if '续' in low_ctx or '同人' in low_ctx:
            sm = re.search(r'续\s*(' + num_atom + r')', low_ctx)
            vol = 90.0 + (float(SmartTitleUtils.extract_number_from_string(sm.group(1)))
                          if sm and SmartTitleUtils.extract_number_from_string(sm.group(1)) is not None else 0.0)

        # ── 3b. 终卷 / 終卷：排在所有数字卷与续作之后、番外之前 ──
        # normalize_match_text 已把 終 归一为 终，故只需检查 终卷。
        if '终卷' in low_ctx:
            vol = 98.0

        # ── 4. 番外 / 外传：永远最后 ──
        if '番外' in low_ctx or '外传' in low_ctx:
            vol = 99.0

        # ── 5. 真实章节号：取最后一个「非卷标括号」内的首个数字范围 ──
        chap = None
        for mm in re.finditer(r'[\(（]([^\(\)（）]*)[\)）]', low):
            inner = mm.group(1)
            if re.search(r'[卷部册集]', inner):  # 这是卷括号，跳过
                continue
            num = re.search(r'([0-9０-９]+(?:\.[0-9０-９]+)?)', inner)
            if num:
                chap = float(num.group(1))
        if chap is None:
            # 退而从整标题取首个数字
            num = re.search(r'([0-9０-９]+(?:\.[0-9０-９]+)?)', low)
            chap = float(num.group(1)) if num else None
        if chap is None:
            # 中文/大写中文/罗马数字章节号（如「第三章」「第十章」「第III章」）：
            # 标题中无阿拉伯数字，复用 extract_chapter_info 已解析出的章节号，
            # 避免所有汉字章节号都落成 0.0 而排到「1-2」之前。
            info = SmartTitleUtils.extract_chapter_info(title)
            if info and info[0] not in (None, -1):
                start = info[0]
                if isinstance(start, (int, float)):
                    chap = float(start)
                elif isinstance(start, tuple) and start:
                    chap = float(start[-1])
        if chap is None:
            # 裸中文数字章号（如「二十章」「三回」，无「第」且无括号）兜底
            cn_m = re.search(
                r'([零一二三四五六七八九十百千万〇壹贰叁肆伍陆柒捌玖拾佰仟萬]+)\s*[章回节]',
                low,
            )
            if cn_m:
                cn_v = SmartTitleUtils.extract_number_from_string(cn_m.group(1))
                if cn_v is not None:
                    chap = float(cn_v)
        if chap is None:
            chap = 0.0

        return (vol, chap)

    @staticmethod
    def _generate_title_with_chapter_info(chapter_infos: list) -> Optional[str]:
        """
        基于已提取的章节信息生成完整智能标题。

        包含：公共前缀 + 章节标记 + 范围 + 完成标记 + 后缀
        chapter_infos 元素为 9 元组（见 extract_chapter_info）。
        """
        # 区分纯标记模式（start == -1）和数字模式
        text_marker_books = [ci for ci in chapter_infos if ci[0] == -1]
        num_books = [ci for ci in chapter_infos if ci[0] != -1]

        # ── 全部是纯标记模式（如 （上）+（下））──
        if not num_books and text_marker_books:
            markers = [ci[4] for ci in chapter_infos if ci[4]]
            combined = ''.join(markers)
            prefix = chapter_infos[0][2]
            suffix = chapter_infos[0][3]
            has_parens = chapter_infos[0][5]
            if has_parens:
                title = f"{prefix}（{combined}）"
            else:
                title = f"{prefix}{combined}"
            if suffix:
                title = f"{title} {suffix}"
            return title.strip()

        if not num_books:
            return None

        # 数字模式：按 start, end 排序（兼容 int 与 (卷,章) 元组的混合）
        num_books.sort(key=lambda x: (
            SmartTitleUtils._chapter_num_key(x[0]),
            SmartTitleUtils._chapter_num_key(x[1]),
        ))
        min_start = num_books[0][0]
        max_end = max(num_books, key=lambda ci: SmartTitleUtils._chapter_num_key(ci[1]))[1]

        # 公共前缀（书名部分）
        # 书名常有省略/缺字现象（如 "小明你去哪里了..." 与
        # "小明， 你去哪里了， 那么多的名川大山"），字符级 commonprefix 会得到
        # 严重截断的碎片（如 "【小明"）；按"字多者优先"原则，只要存在更长
        # 的前缀就取最长者作为书名（同组书籍本就视为同一本书）。
        prefixes = [ci[2] for ci in num_books if ci[2]]
        if prefixes:
            common_prefix = max(prefixes, key=len)
        else:
            common_prefix = ''

        # 章节标记：只取"最小编号那本书"的 marker。
        # 只有当 marker 出现在范围起点的书（如 "序-"、"重置版"）才保留；
        # 若 marker 只出现在后续的书（如 "第二卷第三章"），视为不连续的额外描述，丢弃。
        detected_marker = num_books[0][4]
        if detected_marker == '第':
            # "第" 为纯章节框定词，合并时去除
            detected_marker = ''

        # 后缀处理（清理状态标记/备份时间戳，保留作者等有效信息）
        # "［未完结］" 是「未完」，绝不能当作「完结」；且提取完成标记时
        # 不得把同一后缀里的「作者：XXX」一起丢掉。
        COMPLETION_TOKEN = '\x00COMPLETION\x00'
        STATUS_RE = re.compile(
            r'[\[［(（【《「『]\s*(?P<body>(?:尚未|未|已)?\s*'
            r'(?:完结|完結|完本|未完|全本|连载中|連載中))\s*[\]］)）】》」』]')
        BACKUP_STAMP_RE = re.compile(r'[_\s\-]*\d{8}[_\-]\d{6}\s*$')
        COMPLETION_WORD_RE = re.compile(r'(?<![未尚])(?:已\s*)?(?:完结|完結|完本|全本)')
        AUTHOR_RE = re.compile(r'(作\s*者\s*[:：]\s*)([^\s\[［(（【《「『]+)')

        # 无括号形式（如 "书名 1-5缺2 作者：小红"）中，"缺X" 声明会落入后缀
        # （ci[3]）；先拆分出来：声明部分延后并入缺失章节集合，剩余才参与后缀候选。
        miss_decl_re = re.compile(
            r'^\s*缺\s*[\d０-９一二三四五六七八九十百千万零]+'
            r'(?:\s*[－~\-–—]\s*[\d０-９一二三四五六七八九十百千万零]+)?'
            r'(?:\s*[、，,]\s*[\d０-９一二三四五六七八九十百千万零]+'
            r'(?:\s*[－~\-–—]\s*[\d０-９一二三四五六七八九十百千万零]+)?)*')
        miss_decls = []     # 各书的"缺X"声明（无则为 ''），与 num_books 顺序对应
        rest_suffixes = []  # 拆出声明后的剩余后缀
        for ci in num_books:
            sfx = (ci[3] or '').strip()
            md = miss_decl_re.match(sfx)
            if md:
                miss_decls.append(md.group(0).strip())
                rest_suffixes.append(sfx[md.end():].strip())
            else:
                miss_decls.append('')
                rest_suffixes.append(sfx)

        # 候选后缀选取："去无用字 + 字多者优先"原则。
        # 单章书（start == end）的后缀多为该章的章节标题（如 "【书名】4 心跳加快"），
        # 属于无用字，先剔除；候选优先取多章范围书籍的后缀（如 "作者：小明"），
        # 无多章候选时再回退到全部后缀，最后在候选中取字数最多者。
        def _clean_suffix(s: str) -> str:
            # 清理尾部进度标记，如 " (13/15)"、"(2/3)"，避免污染合并标题
            s = re.sub(r'\(\s*\d+\s*/\s*\d+\s*\)', '', s)
            s = re.sub(r'\.(?:txt|md|epub|azw3|pdf)\s*$', '', s.strip(), flags=re.I)
            s = BACKUP_STAMP_RE.sub('', s)

            def _status_sub(m):
                body = re.sub(r'\s+', '', m.group('body'))
                # 未完结 / 尚未完结 / 连载中：直接剥掉，不产生完成标记
                if body.startswith(('未', '尚未')) or '连载' in body or '連載' in body:
                    return ''
                return COMPLETION_TOKEN

            s = STATUS_RE.sub(_status_sub, s)
            s = COMPLETION_WORD_RE.sub(COMPLETION_TOKEN, s)
            # 无括号范围后的章节量词残留（"151-200章 作者：X" → "作者：X"）
            s = re.sub(r'^\s*章\s+(?=作者)', '', s)
            # 作者名中的路径分隔符/下划线噪声（"风吹林海\MUSE" → "风吹林海MUSE"）
            s = AUTHOR_RE.sub(lambda m: m.group(1) + re.sub(r'[\\_]+', '', m.group(2)), s)
            return re.sub(r'\s+', ' ', s).strip(' ,，、_-')

        range_suffixes = [_clean_suffix(s) for ci, s in zip(num_books, rest_suffixes)
                          if ci[0] != ci[1] and s]
        all_suffixes = [_clean_suffix(s) for s in rest_suffixes if s]
        # 长度比较按展开后的真实文本，避免完成标记占位符虚长而压过「作者：XXX」
        suffix_candidates = [s.replace(COMPLETION_TOKEN, '完结')
                             for s in (range_suffixes or all_suffixes) if s]
        first_suffix = max(suffix_candidates, key=len) if suffix_candidates else ''
        clean_suffix = first_suffix.strip()

        has_parens = any(ci[5] for ci in num_books)
        first_inner = num_books[0][8] if num_books[0][8] else ''

        # 小数/带点编号检测：任意 inner 含小数点
        has_decimal = any('.' in str(ci[8]) for ci in num_books)

        if has_decimal:
            # 带点编号合并：保留第一本书中的"点号前缀"（如 2.3.），
            # 把末尾数字替换为合并后的最大编号。
            first_inner_str = str(first_inner)
            dot_nums = re.findall(r'\d+(?:\.\d+)*', first_inner_str)
            if dot_nums:
                first_num_text = dot_nums[0]
                last_num_text = dot_nums[-1]
                if '.' in last_num_text:
                    pfx, _, _ = last_num_text.rpartition('.')
                    dotted_prefix = pfx + '.'
                else:
                    dotted_prefix = ''
                # 仅当后续书也沿用该点号前缀（或无点号）时才借用前缀
                last_inner_str = str(num_books[-1][8])
                last_has_dot = '.' in last_inner_str
                if dotted_prefix and (
                    not last_has_dot
                    or str(SmartTitleUtils._num_to_str(max_end)).startswith(dotted_prefix)
                ):
                    # 借用前缀时，需去掉 max_end 自身已带的前缀段，避免重复；
                    # 若 max_end 并不含该点号前缀（如从 9.9 跨到 20），则直接使用 max_end 本身。
                    max_end_str = SmartTitleUtils._num_to_str(max_end)
                    if max_end_str.startswith(dotted_prefix):
                        tail = max_end_str[len(dotted_prefix):]
                        new_tail = dotted_prefix + tail
                    else:
                        new_tail = max_end_str
                else:
                    new_tail = SmartTitleUtils._num_to_str(max_end)
                if len(dot_nums) >= 2:
                    sep_match = re.search(r'(?<=\d)\s*([\-–—~－])\s*(?=\d)', first_inner_str)
                    sep = sep_match.group(1) if sep_match else '-'
                    range_text = first_num_text + sep + new_tail
                else:
                    range_text = first_num_text + '-' + new_tail
            else:
                range_text = f"{SmartTitleUtils._num_to_str(min_start)}-{SmartTitleUtils._num_to_str(max_end)}"
        else:
            # 量词（卷/部/册/集/章/回/节）属于"整段范围"的度量单位，
            # 应只在范围末尾出现一次（如 "1-6卷"），不能作为起点后缀（否则变成 "1卷-6卷"）。
            measure_words = set('卷部册集章回节')
            first_book = num_books[0]
            if first_book[0] == first_book[1]:
                # 起点书为单个编号：其后缀作为起点后缀（如 "15上"）；量词除外
                start_suffix = first_book[7]
                if not start_suffix and first_book[6] and first_book[6] not in measure_words:
                    start_suffix = first_book[6]
            else:
                # 起点书为范围：后缀属于范围末端，起点后缀取其自身的（如有）
                start_suffix = first_book[7]
            end_suffix = num_books[-1][6]
            if detected_marker and detected_marker[-1] in '-–—~－':
                # marker 以分隔符结尾（如 "序-"），范围只显示 end
                range_text = f"{SmartTitleUtils._num_to_str(max_end)}{end_suffix}"
            else:
                range_text = f"{SmartTitleUtils._num_to_str(min_start)}{start_suffix}-{SmartTitleUtils._num_to_str(max_end)}{end_suffix}"

        # ── 缺失章节自动检测 ──
        # 在 [min_start, max_end] 范围内找出未被任何书籍覆盖的章节号，
        # 生成如 "缺4、7-8" 的提示。仅当所有章节号为同层级整数
        # （无卷前缀元组、无小数）时检测；marker 以分隔符结尾（"序-3"）时跳过。
        missing_str = ''
        marker_ends_sep = bool(detected_marker) and detected_marker[-1] in '-–—~－'

        def _plain_int(v):
            """章节号规整为纯整数（无卷前缀元组、无小数），失败返回 None"""
            if isinstance(v, bool):
                return None
            if isinstance(v, int):
                return v
            if isinstance(v, float):
                return int(v) if v == int(v) else None
            if isinstance(v, tuple) and len(v) == 1 and isinstance(v[0], int):
                return v[0]
            return None

        starts = [_plain_int(ci[0]) for ci in num_books]
        ends = [_plain_int(ci[1]) for ci in num_books]
        covered = None  # 已覆盖章节集合；None 表示未做缺失检测（小数/跨卷/序章等）
        computed_missing = None
        if not has_decimal and not marker_ends_sep \
                and all(s is not None for s in starts) \
                and all(e is not None for e in ends):
            lo = min(starts)
            hi = max(ends)
            if hi - lo <= 100000:
                covered = set()
                for s, e in zip(starts, ends):
                    if s <= e:
                        covered.update(range(s, e + 1))
                computed_missing = {n for n in range(lo, hi + 1) if n not in covered}

        # 括号内附加信息（缺XX / 番外 / +番外...）：保留在范围之后。
        # 收集各书中非空附加串（按书籍顺序），避免重复拼接。
        # 缺失信息合并：自动检测只能感知范围之间的缺口（如 1-91 与 96-97 之间
        # 的 92-95），无法感知范围内部的缺失（如 "1-91缺84"）；故将输入中的
        # "缺X"解析为章节号后并入缺失集合统一格式化。
        # 补齐判定：某缺号只有被"未声明缺失它的书"覆盖时才视为已补齐
        # （如 "1-9缺3" + "3-15" → 3 已补齐）；仅被声明缺它的那本书的
        # 范围覆盖不算补齐（"1-91缺84" 中的 84 仍缺失）。
        extras = [ci[9] for ci in num_books if len(ci) > 9 and ci[9]]
        if computed_missing is not None:
            def _filled_elsewhere(n):
                """缺号 n 是否已被某本"未声明缺失它"的书覆盖（视为已补齐）"""
                for s, e, ci, d in zip(starts, ends, num_books, miss_decls):
                    if s is not None and e is not None and s <= n <= e:
                        declared = SmartTitleUtils._parse_missing_chapters(
                            (ci[9] or '') + d)
                        if n not in declared:
                            return True
                return False

            merged_missing = set(computed_missing)
            kept_extras = []
            # 收集来源：括号内 extra（ci[9]）+ 无括号时落入后缀的声明（miss_decls）
            for ex in extras:
                if ex.startswith('缺'):
                    for n in SmartTitleUtils._parse_missing_chapters(ex):
                        if not _filled_elsewhere(n):
                            merged_missing.add(n)
                else:
                    kept_extras.append(ex)
            for d in miss_decls:
                if d:
                    for n in SmartTitleUtils._parse_missing_chapters(d):
                        if not _filled_elsewhere(n):
                            merged_missing.add(n)
            extras = kept_extras
            missing_str = SmartTitleUtils._format_missing_chapters(merged_missing)
        else:
            missing_str = ''
        if missing_str or extras:
            seen = set()
            extra_str = ''
            for ex in extras:
                if ex not in seen:
                    seen.add(ex)
                    extra_str += ex
            if missing_str:
                # 缺失提示与范围数字之间以空格分隔，如 "1-11 缺4、7-8"
                extra_str = ' ' + missing_str + extra_str
            range_text = range_text + extra_str

        # 组装书名：书名前缀 + 章节范围 + 后缀。
        # 前缀与章节范围之间：若前缀以中文闭合包裹符结尾、且章节以中文开放包裹符开头，
        # 则不插入空格（如 【猎妻】（1-9））；否则（如英文书名）加空格。
        # 后缀（完成标记 / 作者等）前始终加空格。
        CLOSE_WRAP = '】》」』'
        OPEN_WRAP = '（《【'

        range_part = ''
        if detected_marker:
            # marker 分支：不保留括号内首尾空格，marker 以分隔符结尾时不加空格
            sep = '' if detected_marker[-1] in '-–—~－' else ' '
            range_part = f"（{detected_marker}{sep}{range_text}）"
        else:
            # 无 marker：保留第一本书括号内原始首尾空格（如 " 1-41 " → "（ 1-42 ）"）；
            # 统一用括号包裹范围（如 【书名】1-3 → 【书名】（1-3）），便于容纳缺失提示
            ls = ' ' if str(first_inner).startswith(' ') else ''
            rs = ' ' if str(first_inner).endswith(' ') else ''
            range_part = f"（{ls}{range_text}{rs}）"

        parts = []
        if common_prefix:
            parts.append(common_prefix)
            if range_part:
                no_space = common_prefix[-1:] in CLOSE_WRAP or range_part[:1] in OPEN_WRAP
                parts.append(range_part if no_space else ' ' + range_part)
        elif range_part:
            parts.append(range_part)

        if clean_suffix:
            parts.append(' ' + clean_suffix.replace(COMPLETION_TOKEN, '完结'))

        smart_title = ''.join(parts)
        smart_title = re.sub(r'\s+', ' ', smart_title).strip()
        return smart_title if smart_title else None

    @staticmethod
    def _generate_title_from_common_prefix(titles: List[str]) -> Optional[str]:
        """
        当无法从标题中提取章节信息时，通过找公共前缀来生成简单合并标题。
        
        适用场景：
        - 所有书名完全相同或高度相似
        - 标题中不含可识别的数字格式
        
        不适用场景（返回None）：
        - 书名完全不同（如不同的书被误归为一组）
        - 公共前缀太短（如只有【等符号）
        
        Returns:
            公共前缀作为标题，或 None（书名不相似时）
        """
        if not titles or len(titles) < 2:
            return None

        # 清理标题
        cleaned_titles = [title.strip() for title in titles if title.strip()]
        if len(cleaned_titles) < 2:
            return None

        # 找最长公共前缀：先归一化（简繁/全半角/大小写），再映射回第一本书的原文
        norm_titles = [normalize_match_text(t, collapse_spaces=False) for t in cleaned_titles]
        norm_prefix = os.path.commonprefix(norm_titles)
        if not norm_prefix:
            return None

        original = cleaned_titles[0]
        _, mapping = normalize_match_text_with_map(original)
        if len(norm_prefix) > len(mapping):
            common_prefix = os.path.commonprefix(cleaned_titles)
        else:
            common_prefix = original[:mapping[len(norm_prefix) - 1] + 1]
        common_prefix = common_prefix.strip()

        # ── 过滤无意义的公共前缀 ──
        
        # 1. 公共前缀太短（少于3个字符），说明书名不相似
        if len(norm_prefix) < 3:
            return None
        
        # 2. 公共前缀只是标点符号（如【、[、( 等）
        if all(c in '【】[]()（）《》<>「」『』""''—-~～' for c in common_prefix):
            return None
        
        # 3. 如果公共前缀截断了中文字符，检查是否值得保留
        if len(norm_prefix) < len(norm_titles[0]):
            next_char_pos = mapping[len(norm_prefix)] if len(norm_prefix) < len(mapping) else len(original)
            if next_char_pos < len(original):
                char = original[next_char_pos]
                # 截断了中文，且前缀本身不够有意义的长度
                if '\u4e00' <= char <= '\u9fff' and len(norm_prefix) < 5:
                    return None

        # 4. 检查书名相似度：如果公共前缀占比太小，说明书名不相似
        avg_len = sum(len(t) for t in norm_titles) / len(norm_titles)
        if avg_len > 0 and len(norm_prefix) / avg_len < 0.3:
            # 公共前缀不足平均长度的30%，认为不相似
            return None

        return common_prefix

    @staticmethod
    def sort_books_by_chapter(books: List[Any], title_key: str = 'novel_title') -> tuple:
        """
        按书名中的章节号对书籍列表进行升序排序。

        策略（非全有或全无）：
        - 能提取到数字章节号的书籍，按 (start, end) 升序排在前部；
        - 无法提取（或无数字，如「番外」「（上）」「（下）」）的书籍，
          按书名正序排到末尾，避免因为个别书籍解析失败而整体不排序。

        Args:
            books: 书籍列表（每个元素需包含 title_key 对应的字段）
            title_key: 书名字段名，默认为 'novel_title'

        Returns:
            (sorted_books, success) 元组
            - sorted_books: 排序后的书籍列表
            - success: 始终为 True（本方法总会给出一个有序列表）
        """
        if len(books) < 2:
            return books, True

        indexed = []
        for idx, book in enumerate(books):
            title = book.get(title_key, '') if isinstance(book, dict) else getattr(book, title_key, '')
            info = SmartTitleUtils.extract_chapter_info(title)
            part_rank = SmartTitleUtils._chapter_part_rank(title)
            pure_marker = ''
            if not info:
                pure_marker = SmartTitleUtils._pure_marker_text(title)
            if (info and info[0] == -1) or pure_marker:
                # 纯标记（序/前/上/中/下/终/完）：按标记语义安排锚点，
                # 不再一律丢到末尾按书名码点排（否则 上 < 下 < 中 乱排）。
                marker = (info[4] if info else '') or pure_marker
                if any(c in marker for c in '序前'):
                    vol, chap, end = 0.0, -2.0, -2.0
                elif any(c in marker for c in '终完'):
                    vol, chap, end = 1.0, 1e9, 1e9
                else:
                    vol, chap, end = 0.0, 0.0, 0.0
                indexed.append((vol, chap, end, part_rank, idx, book, title))
            elif info and info[0] != -1:
                # 数字章节号：提取「卷序 + 真实章节号」两级键，保证
                # 序/前 → 普通卷 → 第二卷 → 同人续 → 终卷 → 番外 按人类阅读顺序，
                # 卷内按真实章节号升序，同号按分册顺序键（上→中→下）升序。
                vol, chap = SmartTitleUtils._volume_chapter_key(title)
                # end 仍用于同卷同章起点时的稳定排序（取范围末端）
                end_raw = info[1]
                if isinstance(end_raw, (int, float)):
                    end = float(end_raw)
                elif isinstance(end_raw, tuple) and end_raw:
                    end = float(end_raw[-1])
                else:
                    end = chap
                indexed.append((vol, chap, end, part_rank, idx, book, title))
            else:
                # 完全无法提取章节号：放到末尾，按书名排序
                indexed.append((float('inf'), float('inf'), float('inf'), (9,), idx, book, title))

        # 排序键：卷序 → 章节号 → 章节范围末端 → 分册顺序 → 书名 → 原始顺序
        indexed.sort(
            key=lambda x: (
                x[0], x[1], x[2], x[3], normalize_match_text(x[6] or ''), x[4]
            )
        )

        sorted_books = [item[5] for item in indexed]
        return sorted_books, True
