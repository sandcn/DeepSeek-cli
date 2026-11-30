"""StyledRun 换行/截断工具 — wrap_runs_by_width + truncate 系列。

模块边界（2026-08-05 架构优化）：从 ``ink/helpers.py`` 拆分——StyledRun
序列的宽度换行与截断为独立职责（纯函数，依赖 ``_width`` 与 ``output``
的 StyledRun/Line），供 ``_layout_measure``（TEXT 测量换行）/``_style_utils``
（无）/``_border_box``（标题截断）/``helpers`` 门面共享。
"""

from __future__ import annotations

from src._text_width import cluster_width, grapheme_spans, needs_grapheme_clusters
from src.tui._width import wcswidth_simple
from src.tui.core.style import Style
from .output import StyledRun, Line
from ._ansi_utils import _is_plain_ascii_fast


def _span_slices(runs: list[StyledRun]):
    """把 StyledRun 列表展平为「拼接文本 + 片段索引表」（切片快路径共用）。

    Returns:
        ``(text, (span_start, span_end, span_style, span_link))``——``span_start``
        为每段在拼接文本中的起始偏移（升序，供 ``bisect`` 二分定位）。
    """
    span_start: list[int] = []
    span_end: list[int] = []
    span_style: list = []
    span_link: list = []
    parts: list[str] = []
    pos = 0
    for r in runs:
        t = r.text
        span_start.append(pos)
        span_end.append(pos + len(t))
        span_style.append(r.style)
        span_link.append(r.link)
        parts.append(t)
        pos += len(t)
    return "".join(parts), (span_start, span_end, span_style, span_link)


def _collect_span_range(text: str, spans, start: int, end: int) -> list[StyledRun]:
    """把拼接文本 ``[start, end)`` 按片段边界切分为 StyledRun 列表。"""
    from bisect import bisect_right

    span_start, span_end, span_style, span_link = spans
    n_spans = len(span_start)
    idx = bisect_right(span_start, start) - 1
    if idx < 0:
        idx = 0
    out: list[StyledRun] = []
    while idx < n_spans:
        a = span_start[idx]
        if a >= end:
            break
        b = span_end[idx]
        lo = a if a > start else start
        hi = b if b < end else end
        if lo < hi:
            out.append(StyledRun(text[lo:hi], span_style[idx], span_link[idx]))
        idx += 1
    return out


def _iter_cluster_spans(text: str):
    """逐个字形簇返回 ``(start, end, cluster, width)``（字符索引左闭右开）。"""
    for start, end, cluster in grapheme_spans(text):
        yield start, end, cluster, cluster_width(cluster)


def _emit_span_range(line: Line, text: str, spans, start: int, end: int) -> None:
    """把拼接文本 ``[start, end)`` 按片段边界切分后追加到 ``line``。

    二分定位首个覆盖 start 的片段（避免逐行全量扫描 → O(lines × spans)
    退化），再沿实际重叠片段追加（样式 / 链接随片段保留）。
    """
    for run in _collect_span_range(text, spans, start, end):
        line.append(run.text, run.style, run.link)


def wrap_runs_by_width(runs: list[StyledRun], max_width: int, hard: bool = False) -> list[Line]:
    """将 StyledRun 序列按显示宽度换行为多行。

    ``\\n`` 作为强制换行符：直接结束当前行（react-ink Text 语义——文本
    按 ``\\n`` 拆分为多个逻辑行，再对各逻辑行按宽度 wrap）。修复前 ``\\n``
    被当作零宽字符留在行内（宽度测量正确但渲染出单行含字面换行符，
    终端按物理行拆分破坏行级 diff 宽度不变量）。

    词边界换行（方向8）：超宽且当前行内含空格断点时**优先在空格处断行**
    （react-ink ``textWrap="wrap"`` 语义——保留词完整性）。断点取行内最后
    一个空格（空格不保留在行尾；下一行从空格后开始）；行首空格不成为断点。
    无空格断点（长单词/长 CJK）时回退字符级硬拆（与既有行为一致，
    ``test_wrap_by_width``/``test_wrap_cjk`` 锁定）。样式跨行保持
    （相邻同 style 字符经 ``Line.append`` 自动合并）。

    ``hard=True``（react-ink ``textWrap="hard"`` 语义，方向 G）：忽略空格
    断点，始终字符级硬拆——每行填满 max_width（必要时拆词）。与默认
    wrap 模式的差异仅在「行内存在空格断点时」——hard 不保留词完整性。

    Args:
        runs: StyledRun 列表（连续片段）。
        max_width: 每行最大显示宽度；<=0 表示不换行。
        hard: True 时字符级硬拆（忽略空格断点）；默认 False（词边界换行）。

    Returns:
        换行后的 Line 列表。
    """
    if max_width <= 0:
        # ★ BUG-34（review 方向）：width<=0 早返回也按 ``\n`` 拆行——修复前
        #   含换行文本被原样拼进单行（Line 内嵌字面换行符，终端按物理行拆分，
        #   破坏行级 diff 宽度不变量；与正宽路径的 ``\n`` 强制换行语义不一致）。
        # ★ BUG-70（review 方向，空行语义）：``a\n\nb`` 在零宽分支丢中间空行
        #   （产出 ``["a","b"]``）——修复前 ``if cur.runs`` 只在行非空时结束，
        #   空行（``\n`` 紧邻）被静默丢弃；正宽分支（行首 ``\n`` 产生空行）与
        #   FrameBuilder 均保留空行。修复：每个 ``\n`` 无条件结束当前行
        #   （空行也 append），与正宽/FrameBuilder 语义一致。
        lines_flat: list[Line] = []
        cur = Line()
        for run in runs:
            segs = run.text.split("\n")
            for si, seg in enumerate(segs):
                if si > 0:
                    lines_flat.append(cur)
                    cur = Line()
                if seg:
                    cur.append(seg, run.style, run.link)
        if cur.runs:
            lines_flat.append(cur)
        return lines_flat
    # ★ 性能（通用单行快路径）：所有 run 无换行且总显示宽度不超过 ``max_width``
    #   ——无需换行/词边界计算，直接返回单行（O(runs) 的 ``run.width`` 求和，
    #   免逐字符展开 + ``wcswidth_simple`` 扫描）。这是**流式预览行的绝对
    #   多数形态**（代码行/表格单元格/普通段落行通常远窄于终端宽度）：修复前
    #   通用路径对每个字符构造 tuple 并测宽，含 CJK 的多 run 行（代码注释 /
    #   中英混排）每行 ~0.09ms；120 行预览每帧全量重换行时单帧 >10ms
    #   （长代码块/大表格流式卡顿）。不超宽时硬拆/词边界均不触发，产出与
    #   通用路径严格等价（单行、run 顺序与样式不变）。
    if runs:
        total = 0
        fit = True
        has_text = False
        special_runs = False
        for run in runs:
            text = run.text
            if "\n" in text:
                fit = False
                break
            if text:
                has_text = True
            if needs_grapheme_clusters(text):
                special_runs = True
            total += run.width
            if total > max_width:
                fit = False
                break
        if fit and special_runs:
            # run 边界可能落在同一字形簇内（base 与 skin tone / ZWJ /
            # keycap 被拆成不同 run），逐 run 宽度之和不等于实际显示宽度
            # ——按拼接文本重测。
            total = wcswidth_simple("".join(run.text for run in runs))
            if total > max_width:
                fit = False
        if fit and has_text:
            return [Line(list(runs))]
    # ★ 性能（纯 ASCII 批量快路径，PERF-22）：单 run 且文本为可打印 ASCII
    #   （0x21-0x7E，无空格/换行/控制字符）时——每字符宽度恒 1、无词边界
    #   断点（无空格）、无强制换行（无 ``\n``）→ 按 max_width 直接字符串
    #   切片分段（C 级切片，免 100k 字符逐字符展开 tuple + wcswidth_simple
    #   调用 + 逐字符 append）。与通用路径语义等价（字符级硬拆、每行
    #   max_width 字符、保持样式）。100k 字符 wrap 从 ~0.42s → ~0.01s。
    if len(runs) == 1:
        _run = runs[0]
        _text = _run.text
        if _text and _is_plain_ascii_fast(_text):
            style = _run.style
            mw = max_width
            return [
                Line([StyledRun(_text[i:i + mw], style, _run.link)])
                for i in range(0, len(_text), mw)
            ]
    # ★ 性能（多 run 纯 ASCII 快路径）：所有 run 均为非空可打印 ASCII 时——
    #   每字符宽度恒 1（免逐字符 ``wcswidth_simple``）、无 ``\n``（isprintable
    #   排除换行）、空格断点用 ``str.rfind``（C 级）——按 span 切片产出，免
    #   通用路径的 ``items`` 逐字符 tuple 展开（长文本 / 语法高亮多 run 场景
    #   显著提速）。语义与通用路径等价（字符级硬拆 / 词边界 / 样式分段）。
    if runs and all(r.text and r.text.isascii() and r.text.isprintable() for r in runs):
        ascii_text, spans = _span_slices(runs)
        n_ascii = len(ascii_text)
        if n_ascii:
            out_lines: list[Line] = []
            i = 0
            while i < n_ascii:
                end = i + max_width
                if end >= n_ascii:
                    ln = Line()
                    _emit_span_range(ln, ascii_text, spans, i, n_ascii)
                    if ln.runs:
                        out_lines.append(ln)
                    break
                # 词边界断点：通用算法在「首个放不下的字符」（索引 end）处也
                # 记录空格断点（记录先于超宽判断）→ 断点范围含索引 end。
                if not hard:
                    sp = ascii_text.rfind(" ", i, end + 1)
                    # ★ 半行约束（与通用路径 / ``wrap_line`` 同口径）：断点
                    #   左侧内容不足半行时不回退——否则行首标记（``• `` /
                    #   ``1. ``）后的唯一空格会成为断点，首行只剩标记本身。
                    #   ASCII 每字符宽 1，空格左侧宽度即 ``sp - i``。
                    if sp > i and (sp - i) * 2 >= max_width:
                        ln = Line()
                        _emit_span_range(ln, ascii_text, spans, i, sp)
                        if ln.runs:
                            out_lines.append(ln)
                        i = sp + 1
                        continue
                ln = Line()
                _emit_span_range(ln, ascii_text, spans, i, end)
                if ln.runs:
                    out_lines.append(ln)
                i = end
            return out_lines

    # ★ 性能（等宽宽字符快路径）：整段字符显示宽度**全为 2**（CJK / 全角 /
    #   emoji 等宽行——超长中文单行的常见形态）时按固定步长切分，免逐字符
    #   ``wcswidth_simple`` 与逐字符贪心扫描。判定严格：宽度总和 == 2×字符数
    #   ⟺ 每个字符宽 2（宽度取值 0/1/2，含零宽或宽 1 字符时时不成立）。
    #   全宽 2 ⇒ 无空格 / 无 ``\n`` ⇒ 无词边界与强制换行分支，``hard`` 无差异。
    total_w = 0
    n_chars = 0
    for r in runs:
        t = r.text
        if not t:
            continue
        n_chars += len(t)
        total_w += r.width
    if n_chars and total_w == 2 * n_chars and not needs_grapheme_clusters(
        "".join(r.text for r in runs)
    ):
        per_line = max_width // 2
        if per_line > 0:
            text2, spans2 = _span_slices(runs)
            out2: list[Line] = []
            i = 0
            while i < n_chars:
                end = i + per_line
                if end > n_chars:
                    end = n_chars
                ln = Line()
                _emit_span_range(ln, text2, spans2, i, end)
                if ln.runs:
                    out2.append(ln)
                i = end
            return out2

    # 展开为 (ch, style, link) 序列——词边界断行需跨 run 追踪行内空格位置
    items: list[tuple[str, Style | None, str | None]] = []
    for run in runs:
        for ch in run.text:
            items.append((ch, run.style, run.link))
    n = len(items)
    if n == 0:
        return []
    # ★ 字形簇原子换行：ZWJ / keycap / 肤色 / 标签序列必须整体放入同一行
    #   （逐码点会拆散组合 emoji，且逐字符宽度求和不等于终端实际列宽）。
    #   仅在特殊码点存在时预计算簇长/簇宽（普通文本保持零额外开销）。
    special = needs_grapheme_clusters("".join(ch for ch, _st, _lk in items))
    cluster_lens = [1] * n
    cluster_widths = [0] * n
    cluster_starts: set[int] = set()
    plain = ""
    if special:
        plain = "".join(ch for ch, _st, _lk in items)
        for c_start, c_end, cluster in grapheme_spans(plain):
            cw = cluster_width(cluster)
            length = c_end - c_start
            cluster_starts.add(c_start)
            for k in range(c_start, c_end):
                cluster_lens[k] = length
                cluster_widths[k] = cw
    lines: list[Line] = []
    i = 0
    while i < n:
        # ★ 断点落在字形簇内部（换行/空格断行可能切开被控制字符吸附的
        #   组合簇，如 "\n" 后跟肤色修饰符）时，预计算的簇长/簇宽从 i 起
        #   不再有效——按剩余文本重算后缀簇元信息（每个断点至多一次）。
        #   修复前按旧簇长推进越过行尾 → 超宽行 / ``items[k]`` 越界
        #   IndexError。
        if special and i not in cluster_starts:
            for c_start, c_end, cluster in grapheme_spans(plain[i:]):
                cw = cluster_width(cluster)
                length = c_end - c_start
                cluster_starts.add(i + c_start)
                for k in range(i + c_start, i + c_end):
                    cluster_lens[k] = length
                    cluster_widths[k] = cw
        # 贪心填充一行（不超 max_width）
        j = i
        width = 0
        last_space = -1  # 本行内最后一个空格的索引（绝对）
        #: 该空格**左侧**已填充的显示宽度（断点回退量判定用，见下方半行约束）
        last_space_w = 0
        while j < n:
            ch = items[j][0]
            if ch == "\n":
                break  # 强制换行
            # ★ 先记录空格断点再判超宽：超宽字符本身是空格时（行恰好填满
            #   后在空格前断行），该空格须作为断点（end=空格、下一行从空格
            #   后开始）——修复前 break 在 last_space 记录之前，行内最后一个
            #   空格未被记录，断点回退到字符级 → 下一行以空格开头（如
            #   "brown" 被拆成 " brow"/"n"）。
            # ★ 字形簇原子性：仅「独立空格簇」可作为断点——空格被 ZWJ
            #   吞入组合簇（如 " \u200d"）时按空格断行会让下一行从簇内部
            #   开始，预计算的 cluster_lens/cluster_widths 失效（按整簇
            #   推进越过行尾 → 超宽行 / ``items[k]`` 越界 IndexError）。
            if ch == " " and (not special or cluster_lens[j] == 1):
                last_space = j
                last_space_w = width
            if special:
                cw = cluster_widths[j]
                advance = cluster_lens[j]
            else:
                cw = wcswidth_simple(ch)
                advance = 1
            if width + cw > max_width and j > i:
                break
            width += cw
            j += advance
        # ★ P1（review 修复，行宽不变量）：行首单字符超宽（``max_width`` < 该字符
        #   显示宽度，如 width=1 遇 CJK 宽 2）——内层循环的 ``and j > i`` 使首字符
        #   被无条件接受 → 产出**超宽行**（``Line.width`` 2 > max_width 1），违反
        #   本函数「每行最大显示宽度」契约；而 ``_paint_impl`` 的 TEXT 分支不做
        #   水平裁剪 → 溢出列经 ``_merge_line`` 覆盖相邻元素内容（E-OVERFLOW-GUARD
        #   破坏）。同项目 ``_input_layout._wrap_by_width`` 的 L1 已确立「宁可窄
        #   不可宽：放不下的字符跳过，不产生超宽行」语义，本函数对齐：跳过该字符
        #   （每轮至少推进 1 字符，无死循环），不为它产出超宽行（该字符无法在给定
        #   宽度内呈现，丢弃优于破坏行宽不变量）。
        step = cluster_lens[i] if special else 1
        if j == i + step and width > max_width:
            i += step
            continue
        if j == i:
            # ★ P3（review）：此处仅剩「行首强制换行」一种可能——修复前还有
            #   「行首字符即超宽：硬塞一个字符」分支，但内层循环的
            #   ``and j > i`` 条件保证首字符超宽时仍推进 j（``j == i`` 不可能
            #   由超宽产生），该分支不可达（死代码）→ 删除。
            #   行首强制换行：产生空行（Newline 组件渲染语义）
            lines.append(Line())
            i += 1
            continue
        elif j < n and items[j][0] == "\n":
            # 强制换行：本行到 \n 前，下一行从 \n 后开始
            end = j
            next_i = j + 1
        elif (j < n and last_space > i and not hard
              and last_space_w * 2 >= max_width):
            # 词边界断行：本行到空格前（不含空格），下一行从空格后开始。
            # ★ 半行约束（与 ``renderer.ansi.helpers.wrap_line`` 同口径）：
            #   断点左侧内容须占本行可用宽度的一半以上，否则视为「过于靠前」
            #   → 回退字符级硬拆。行首标记（``• `` / ``│ `` / ``1. `` / 容器
            #   缩进）后的空格常是该行**唯一**的空格断点——无此约束时首行只
            #   输出标记本身（``•`` / ``1.``），内容整体挤到下一行（列表项
            #   「标记单独一行」的渲染错乱）。
            end = last_space
            next_i = last_space + 1
        else:
            # 无空格断点：字符级断开（本行到 j）
            end = j
            next_i = j
        line = Line()
        # ★ 方向8（性能）：段级 join 追加（同 style 字符累积到 list，一次
        #   join 后 append）——修复前逐字符 ``line.append(ch, st)`` 在
        #   大单行（100k 字符）下 ``last.text + text`` 反复复制累积串导致
        #   O(n²)（100k 字符 wrap 耗 1.5s+）。行宽有界，同 style 段 join
        #   成本 O(行宽)；样式切换处段级拆分（跨 style 不合并）。
        chars: list[str] = []
        seg_style = items[i][1] if i < end else None
        seg_link = items[i][2] if i < end else None
        for k in range(i, end):
            ch, st, lk = items[k]
            if st != seg_style or lk != seg_link:
                if chars:
                    line.append("".join(chars), seg_style, seg_link)
                    chars = []
                seg_style = st
                seg_link = lk
            chars.append(ch)
        if chars:
            line.append("".join(chars), seg_style, seg_link)
        if line.runs:
            lines.append(line)
        i = next_i
    return lines


def _first_logical_line_runs(runs: list[StyledRun]) -> list[StyledRun]:
    """截取 runs 的第一个逻辑行（``\\n`` 前），保持样式。

    行级 diff 宽度不变量要求每个 ink Line 不内嵌字面换行符——truncate 系列
    （单行截断语义）对含 ``\\n`` 的 styled 输入须先归一化为首个逻辑行，避免
    截断结果保留字面 ``\\n``（渲染时终端按物理行拆分，破坏行级 diff）。

    Args:
        runs: StyledRun 列表（连续片段）。

    Returns:
        首个 ``\\n`` 前的 runs 子集（原样式）；无 ``\\n`` 时返回原列表引用
        （零拷贝，热路径快路径）。
    """
    for run in runs:
        if "\n" in run.text:
            break
    else:
        return runs  # 无换行：原引用返回（免拷贝）
    out: list[StyledRun] = []
    for run in runs:
        idx = run.text.find("\n")
        if idx < 0:
            out.append(run)
            continue
        if idx > 0:
            out.append(StyledRun(run.text[:idx], run.style, run.link))
        break  # 首个 \n 后的内容全部丢弃（单行截断语义）
    return out


def _truncate_runs_budget(runs: list[StyledRun], budget: int) -> list[StyledRun]:
    """按显示宽度预算截断 runs（字形簇原子，跨 run 样式保持）。"""
    if budget <= 0 or not runs:
        return []
    text, spans = _span_slices(runs)
    width = 0
    end = 0
    for _start, c_end, _cluster, cw in _iter_cluster_spans(text):
        if width + cw > budget:
            break
        width += cw
        end = c_end
    if end <= 0:
        return []
    # 一次性按原样式片段切片（不逐簇生成 run——同一样式应保持合并，
    # 避免每个字符一个 StyledRun 导致 ANSI 逐字符重置、文本子串断言失效）。
    return _collect_span_range(text, spans, 0, end)


def truncate_runs(runs: list[StyledRun], max_width: int) -> list[StyledRun]:
    """将 StyledRun 序列截断至 max_width 显示宽度（保持样式）。

    超宽部分丢弃；截断点在字符边界，不拆分宽字符（CJK）。

    含 ``\\n`` 文本先归一化为首个逻辑行（单行截断语义，防字面换行破坏行宽）。
    """
    # ★ P3（review）：边界口径与同族统一为 ``<= 0``（``truncate_runs_ellipsis``/
    #   ``_start``/``_middle``/``truncate_line`` 均 ``<= 0``）——修复前为 ``< 0``，
    #   与 ``truncate_line`` docstring 声称的「同族统一」不符（max_width=0 行为
    #   等价但口径分裂）。
    if max_width <= 0:
        return []
    runs = _first_logical_line_runs(runs)
    # ★ 性能（TUI 流式英文渲染）：总宽不超过上限时直接返回副本——免逐字符
    #   ``wcswidth_simple`` 判定与 ``buf += ch`` 拼接。修复前对每个 live 行
    #   （绝大多数不超宽）也走逐字符循环（行宽 ~100 → 每帧上百次宽度查询 ×
    #   每次流式 write 的最后一行）。
    if _runs_total_width(runs) <= max_width:
        return list(runs)
    if needs_grapheme_clusters("".join(r.text for r in runs)):
        # 字形簇原子截断：不把 ZWJ / keycap / 肤色序列切成两半。
        return _truncate_runs_budget(runs, max_width)
    out: list[StyledRun] = []
    width = 0
    for run in runs:
        if width >= max_width:
            break
        buf = ""
        for ch in run.text:
            cw = wcswidth_simple(ch)
            if width + cw > max_width:
                break
            buf += ch
            width += cw
        if buf:
            out.append(StyledRun(buf, run.style, run.link))
    return out


def truncate_runs_ellipsis(runs: list[StyledRun], max_width: int) -> list[StyledRun]:
    """将 StyledRun 序列截断至 max_width 显示宽度并追加省略号 ``…``（保持样式）。

    内容不超过 max_width 时原样返回（不追加省略号）；超过时截断内容至
    max_width-1 宽度（不拆分宽字符 CJK，宽度依据 ``wcswidth_simple``）并
    追加 ``…``（宽度 1）。省略号沿用截断点所在 run 的样式（与截断内容
    同 run，保持样式一致性）。

    含 ``\\n`` 文本先归一化为首个逻辑行（单行截断语义，防字面换行破坏行宽）。

    Args:
        runs: StyledRun 列表（连续片段）。
        max_width: 最大显示宽度；<=0 返回空列表。

    Returns:
        截断后的 StyledRun 列表（总宽度 <= max_width）。
    """
    # ★ P3-11（review 方向）：边界统一为 ``<= 0``——与 truncate_runs_start/
    #   truncate_runs_middle 一致（修复前 `< 0`：max_width=0 落入主逻辑，
    #   budget=-1 等边界分支依赖后续逻辑兜底；显式早返回语义更清晰）。
    if max_width <= 0:
        return []
    runs = _first_logical_line_runs(runs)
    if _runs_total_width(runs) <= max_width:
        return list(runs)
    if needs_grapheme_clusters("".join(r.text for r in runs)):
        out = _truncate_runs_budget(runs, max_width - 1)
        width = _runs_total_width(out)
        ellipsis_style = out[-1].style if out else (runs[0].style if runs else None)
        if width < max_width:
            out.append(StyledRun("…", ellipsis_style))
        return out
    budget = max_width - 1
    trunc_out: list[StyledRun] = []
    tail_style: Style | None = runs[0].style if runs else None
    width = 0
    for run in runs:
        if width >= budget:
            break
        buf = ""
        for ch in run.text:
            cw = wcswidth_simple(ch)
            if width + cw > budget:
                break
            buf += ch
            width += cw
        if buf:
            trunc_out.append(StyledRun(buf, run.style, run.link))
            tail_style = run.style
    if width < max_width:
        trunc_out.append(StyledRun("…", tail_style))
    return trunc_out


def _runs_total_width(runs: list[StyledRun]) -> int:
    """StyledRun 序列总显示宽度（跨 run 字形簇安全）。

    run 边界可能落在同一字形簇内（不同样式把 base 与 skin tone / ZWJ /
    keycap 拆开）——逐 run 宽度之和会高估/低估，含特殊码点时按拼接文本测宽。
    """
    if any(needs_grapheme_clusters(r.text) for r in runs):
        return wcswidth_simple("".join(r.text for r in runs))
    total = 0
    for run in runs:
        total += run.width
    return total


def _keep_head(runs: list[StyledRun], budget: int) -> list[StyledRun]:
    """保留 runs 开头最多 budget 宽度（保持 run 顺序与样式，不拆 CJK）。"""
    if needs_grapheme_clusters("".join(r.text for r in runs)):
        return _truncate_runs_budget(runs, budget)
    out: list[StyledRun] = []
    width = 0
    for run in runs:
        if width >= budget:
            break
        buf = ""
        for ch in run.text:
            cw = wcswidth_simple(ch)
            if width + cw > budget:
                break
            buf += ch
            width += cw
        if buf:
            out.append(StyledRun(buf, run.style, run.link))
    return out


def _keep_tail(runs: list[StyledRun], budget: int) -> list[StyledRun]:
    """保留 runs 结尾最多 budget 宽度（结果保持原 run 顺序，不拆 CJK）。

    源 runs 已保证相邻同样式合并（Line.append），故保留尾部即为原序列的
    一个后缀——无需再次合并相邻同样式。
    """
    if needs_grapheme_clusters("".join(r.text for r in runs)):
        text, spans = _span_slices(runs)
        selected_start: int | None = None
        width = 0
        for start, _end, _cluster, cw in reversed(list(_iter_cluster_spans(text))):
            if width + cw > budget:
                break
            selected_start = start
            width += cw
        if selected_start is None:
            return []
        # 选中部分是文本后缀——一次性切片保留原样式片段合并
        return _collect_span_range(text, spans, selected_start, len(text))
    kept: list[StyledRun] = []  # 反向收集
    width = 0
    for run in reversed(runs):
        if width >= budget:
            break
        # ★ P-H7（性能）：逐字符前插 ``buf = ch + buf`` 为 O(n²)（超长行
        #   truncate-start/middle 处理 100k 字符日志时明显卡顿）——改为 list
        #   收集 + 末尾反转拼接 O(n)。
        chars: list[str] = []
        for ch in reversed(run.text):
            cw = wcswidth_simple(ch)
            if width + cw > budget:
                break
            chars.append(ch)  # 反向收集（后序字符在前）
            width += cw
        if chars:
            buf = "".join(reversed(chars))  # 反转恢复字符原序
            kept.append(StyledRun(buf, run.style, run.link))
    kept.reverse()
    return kept


def truncate_runs_start(runs: list[StyledRun], max_width: int) -> list[StyledRun]:
    """truncate-start：省略号在开头，保留尾部内容（react-ink 语义）。

    内容不超过 max_width 时原样返回（不追加省略号）；超过时保留尾部
    ``max_width-1`` 宽度内容（不拆 CJK），开头追加 ``…``（宽度 1）。
    省略号采用尾部首个保留 run 的样式（与内容衔接一致）。

    含 ``\\n`` 文本先归一化为首个逻辑行（单行截断语义，防字面换行破坏行宽）。

    Args:
        runs: StyledRun 列表（连续片段）。
        max_width: 最大显示宽度；<=0 返回空列表。

    Returns:
        截断后的 StyledRun 列表（总宽度 <= max_width）。
    """
    if max_width <= 0:
        return []
    runs = _first_logical_line_runs(runs)
    if _runs_total_width(runs) <= max_width:
        return list(runs)
    tail = _keep_tail(runs, max_width - 1)
    ellipsis_style = tail[0].style if tail else (runs[-1].style if runs else None)
    return [StyledRun("…", ellipsis_style)] + tail


def truncate_runs_middle(runs: list[StyledRun], max_width: int) -> list[StyledRun]:
    """truncate-middle：保留头尾，中间省略号（react-ink 语义）。

    内容不超过 max_width 时原样返回；超过时保留头部 ``(max_width-1)//2``
    宽度与尾部 ``max_width-1-(max_width-1)//2`` 宽度（不拆 CJK），中间
    追加 ``…``（宽度 1）。宽度 <=3 时头部预算不足（省略号+头尾各至少 1 格）
    → 回退 ``truncate-end`` 语义（末尾省略号）。

    含 ``\\n`` 文本先归一化为首个逻辑行（单行截断语义，防字面换行破坏行宽）。

    Args:
        runs: StyledRun 列表（连续片段）。
        max_width: 最大显示宽度；<=0 返回空列表。

    Returns:
        截断后的 StyledRun 列表（总宽度 <= max_width）。
    """
    # ★ P3-11（review 方向）：边界统一为 ``<= 0``——与 truncate_runs_start/
    #   truncate_runs_ellipsis 一致（修复前 `< 0`：max_width=0 落入主逻辑，
    #   经 `<= 3` 分支回退 ellipsis 后仍返回空，行为正确但语义不显式）。
    if max_width <= 0:
        return []
    runs = _first_logical_line_runs(runs)
    if _runs_total_width(runs) <= max_width:
        return list(runs)
    if max_width <= 3:
        return truncate_runs_ellipsis(runs, max_width)
    head_budget = (max_width - 1) // 2
    tail_budget = max_width - 1 - head_budget
    head = _keep_head(runs, head_budget)
    tail = _keep_tail(runs, tail_budget)
    ellipsis_style = head[-1].style if head else (tail[0].style if tail else None)
    return head + [StyledRun("…", ellipsis_style)] + tail


def truncate_line(line: Line, max_width: int) -> Line:
    """将行截断至 max_width 显示宽度（保持样式）。

    超宽部分丢弃；宽度不足时原样返回。截断点在字符边界，
    不拆分宽字符（CJK）。

    含 ``\\n`` 文本先归一化为首个逻辑行（单行截断语义，防字面换行破坏行宽）。

    ★ P3（review）：边界口径与同族统一（``truncate_runs``/``truncate_runs_ellipsis``/
    ``truncate_runs_start``/``truncate_runs_middle`` 均为 ``<= 0``）——修复前
    仅判 ``< 0``，``max_width == 0`` 时走逐字符循环（首个字符即超预算，
    功能等价但口径不一致）。
    """
    if max_width <= 0:
        return Line()
    if line.width <= max_width:
        return line.clone()
    runs = _first_logical_line_runs(line.runs)
    if needs_grapheme_clusters("".join(r.text for r in runs)):
        out = Line()
        for run in _truncate_runs_budget(runs, max_width):
            out.append(run.text, run.style, run.link)
        return out
    out = Line()
    width = 0
    for run in runs:
        # 段级累积：run 内可容纳字符先收集，段末一次 ``Line.append``——
        # 修复前逐字符 append 会与上一 run 反复合并（``StyledRun(last.text+ch)``
        # 整串重测宽），单行截断退化 O(n²)（实测 400 列 11.9ms、800 列 46ms）。
        # 语义等价：Line.append 对同样式相邻段自动合并，故「逐段 append 一次」
        # 与「逐字符 append」产出相同 runs；放不下的字符触发 flush 后返回。
        buf: list[str] = []
        for ch in run.text:
            cw = wcswidth_simple(ch)
            if width + cw > max_width:
                if buf:
                    out.append("".join(buf), run.style)
                return out
            buf.append(ch)
            width += cw
        if buf:
            out.append("".join(buf), run.style)
    return out


def pad_line(line: Line, width: int) -> Line:
    """将行填充至指定宽度（不足补空格；已超宽则截断）。"""
    out = truncate_line(line, width)
    pad = width - out.width
    if pad > 0:
        out.append(" " * pad)
    return out


def wrap_text_hard(text: str, max_width: int, tab_width: int = 4) -> list[str]:
    """按显示宽度把纯文本字符级硬拆为多行（不保留词完整性）。

    供**定宽内容**使用（代码块 / 表格单元格等）：代码行不应按词断行，
    超宽即硬拆。制表符先按 ``tab_width`` 展开（终端列宽语义）。

    与 ``src.tui._input_layout._wrap_by_width``（输入区换行，含 tab 起始列
    与 grapheme cluster 语义）的关系：本函数是「渲染侧最小实现」，复用
    ``wrap_runs_by_width(hard=True)``，不重复实现宽度算法。
    """
    if max_width <= 0:
        return []
    if not text:
        return [""]
    runs = [StyledRun(text.expandtabs(tab_width))]
    lines = wrap_runs_by_width(runs, max_width, hard=True)
    out = ["".join(run.text for run in line.runs) for line in lines]
    return out or [""]


__all__ = [
    "wrap_runs_by_width",
    "wrap_text_hard",
    "_first_logical_line_runs",
    "truncate_runs",
    "truncate_runs_ellipsis",
    "truncate_runs_start",
    "truncate_runs_middle",
    "truncate_line",
    "pad_line",
    "_runs_total_width",
    "_keep_head",
    "_keep_tail",
]
