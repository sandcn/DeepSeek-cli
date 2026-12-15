"""ChatView — 聊天块渲染组件（增量渲染）。

静态历史（已提交块）渲染一次并缓存到 ``model.committed_lines``，每帧经
``committed-chat`` host **直接发射**（免逐字符重绘）；仅未提交块（当前
流式块）常规渲染。大历史下渲染成本 O(live + 新增)，不再 O(全部历史)。

卡片结构：committed_lines 为「卡片文档」（角色头 + 正文 + 空行），经
``committed-chat`` host 原样发射（``props["lines"]`` 即卡片行列表）。
未提交（live）块的**角色头**经 ``_role_header_line`` 在正文行之前发射
（仅 ``committed_line_count == 0`` 时——已增量提交的头已在 committed_lines，
互斥不重复）；正文行仍走 ``_block_styled_lines``（正文-only，不带头）。
content/reasoning 有角色头（content ``▍💬 回答``、reasoning ``▍💭 思考``，
2026-08-16 用户需求）；tool 无角色头（由卡片标题行替代）——live content
直接渲染正文（头经 _role_header_line 发射），live 工具块经 ``ToolCard``
组件（React Ink 组件化，内部 ``tool_card_lines`` 行）发射，与 committed
首次提交互斥。
"""

from __future__ import annotations

import threading

from src.tui.app.model import _role_header_line
from src.tui.app.toolcard import ToolCard
from src.tui.core.style import Style
from src.tui.ink import (
    h, TEXT, StyledRun, StaticLines, use_memo, Column, FRAGMENT,
    wrap_runs_by_width,
)
from src.tui.ink.widgets.livelines import LiveLines
from .subagent_panel import SubAgentCard
# ★ P3-7：time_glow/_fx 模块顶部集中导入（_theme/_fx 仅依赖 core 层，无
#   app 依赖，模块级导入无循环风险）——_ParseLine 自 app.py 迁入本模块后
#   保持同模式（修复前每帧在函数体内重复惰性导入）。
from src.tui.app import _fx
from src.tui.app._theme import time_glow

_S_REASONING = Style(fg=242)

#: 空状态欢迎卡：内容由 ``_welcome`` 模块**单一真源**构建（运行环境信息卡 +
#: 操作引导）；顶部标题栏已展示品牌与版本，此处不重复品牌行。
#: 静态样式（无时间基呼吸——空状态渲染循环空闲跳过，避免每帧重建）；
#: 快照命中模块级缓存（同引用跨帧复用，TEXT ``_wrap_cache`` 引用级命中零
#: 重建）。
#: ★ BEAUTY-25（保留）：**活跃期**（模型已配置 + 流式/工具执行中）欢迎卡
#:   引导符号呼吸化——渲染循环已因动画状态持续 60Hz 推进，零额外渲染成本；
#:   空闲期（无动画状态）回退静态缓存（CPU ~0）。
_WELCOME_DOT_LO = 45
_WELCOME_DOT_HI = 61
_WELCOME_DOT_PERIOD = 8.0

#: 欢迎卡缓存：``(active, width, info_key) → rows``——同快照命中模块级缓存
#: （同引用跨帧复用）；宽度 / 环境信息（模型/模式/主题/目录）/ 活跃态变化时
#: 重建新缓存。
#: ★ P3（review）：缓存为模块级可变对象（跨 AppModel 实例共享）——键含全部
#: 输入故串扰风险低；读写以 ``_WELCOME_CACHE_LOCK`` 保护（渲染线程写 /
#: 多实例读场景下避免读到半更新状态）。
_WELCOME_STATIC_CACHE: list = [None, None]
_WELCOME_CACHE_LOCK = threading.Lock()


def _welcome_info_key(model) -> tuple:
    """欢迎卡环境信息指纹（模型/模式/主题/目录——变化时缓存失效重建）。"""
    from src.tui.app._welcome import environment_info

    try:
        return tuple(environment_info(model))
    except Exception:
        return ()


def _welcome_rows(model, active: bool, width: int) -> list:
    """空状态欢迎卡行 runs 列表（内容单一真源 ``_welcome``；含静态缓存）。

    行结构：环境信息卡（``◆ 标签  值``，值缺省的行跳过）+ 空行 + 3 行引导。
    每行按 width 截断（不拆 CJK，行级 diff 宽度不变量）——截断由
    ``_welcome.welcome_card_rows`` 完成。快照键
    ``(active, width, info_key, dot_fg)`` 命中时返回同一 rows 引用（跨帧零
    重建）；活跃态呼吸色也参与键——色值变化即 miss，保证呼吸动画推进。

    Returns:
        list[list[StyledRun]]——欢迎卡每行 runs。
    """
    from src.tui.app._welcome import welcome_card_rows

    info_key = _welcome_info_key(model)
    dot_fg = 45
    if active:
        dot_fg = time_glow(_WELCOME_DOT_LO, _WELCOME_DOT_HI, _WELCOME_DOT_PERIOD)
    key = (bool(active), int(width or 0), info_key, int(dot_fg))
    with _WELCOME_CACHE_LOCK:
        cached = _WELCOME_STATIC_CACHE
        if cached[0] == key and cached[1] is not None:
            return cached[1]
    active_dot = Style(fg=dot_fg, bold=True)
    rows = [
        [
            StyledRun(text, active_dot if style is not None and style.bold else style)
            for text, style in row
        ]
        for row in welcome_card_rows(model, width)
    ]
    with _WELCOME_CACHE_LOCK:
        _WELCOME_STATIC_CACHE[0] = key
        _WELCOME_STATIC_CACHE[1] = rows
    return rows


def _welcome_elements(model, width: int) -> list:
    """空状态欢迎卡 TEXT 元素列表（活跃期引导符号呼吸，缓存见 ``_welcome_rows``）。

    返回元素**列表**（多行欢迎卡）——ChatView 直接 ``children.extend(...)``。
    每行 TEXT 带索引 key（``welcome-{i}``）。
    """
    st = getattr(model, "status", None)
    active = bool(st is not None and getattr(st, "status_active", False))
    rows = _welcome_rows(model, active, width)
    return [
        h(TEXT, {"key": f"welcome-{i}", "styled": r, "height": 1})
        for i, r in enumerate(rows)
    ]

#: 开放块 live 渲染行数上限（PERF-7 防御）：未提交尾超过该行数时只渲染
#: 最后 N 行（对齐终端 tail 语义）——content/reasoning 块被未提交工具卡
#: 夹住无法增量提交（BUG-4 连续窗口守卫）时，未提交尾随流式持续增长，
#: 每帧全量渲染 O(未提交尾) 导致渲染线程卡顿。限制后中间行暂不显示，
#: 块关闭提交（commit_block）时全部行进入 committed_lines 完整显示。
#: 工具卡不适用（卡片渲染依赖 start==0 标题行逻辑，且自身有 64 行增量
#: 提交阈值）。
_LIVE_TAIL_LINES = 64

#: 未闭合块预览行的 styled 缓存容量上限。预览行随每次 write 整体替换，缓存
#: 键为 (AnsiLine 对象, width)；渲染层对未变化的历史行复用同一对象故可命中，
#: 活动行每次新建（键不命中，不计入膨胀）。超上限整体清空，避免键累积。
_PREVIEW_STYLED_CACHE_MAX = 1024


def _to_styled_runs(line) -> list[StyledRun]:
    """AnsiLine → ink StyledRun 列表（Run.style 直接复用 + URL 超链接附加）。

    ★ 超长单行性能：AnsiLine 的 ``Run`` 已缓存显示宽度（``Run.width``），
    经 ``StyledRun.fast`` 直接采用——修复前每个 run 在 StyledRun 构造期重算
    一次宽度，超长活动行（每帧重渲染尾部窗口）因此每帧多走上千次字符宽度
    判定。两处宽度口径一致（均为 ``cjk_display_width`` / ``_text_width``）。
    """
    runs = getattr(line, "runs", None)
    if runs is None:
        # 兼容纯文本行
        return _attach_links([StyledRun(str(line), None)])
    out: list[StyledRun] = []
    for r in runs:
        text = r.text
        if not text:
            continue
        out.append(StyledRun.fast(text, r.style, None, r.width))
    return _attach_links(out)


#: URL → OSC 8 超链接附加（模块级惰性绑定，避免导入期循环）。
def _attach_links(runs: list[StyledRun]) -> list[StyledRun]:
    """为 runs 中的 URL 附加终端可点击超链接（无 URL 时零开销返回原对象）。"""
    from src.tui.ink.terminal import attach_links
    return attach_links(runs)


def _block_styled_lines(block, start: int = 0, width: int = 0,
                        with_ids: bool = False):
    """将块的行（从 start 起）转为 styled run 列表（块级样式叠加）。

    分支顺序：
      - 关闭块（``_cached_ink_lines`` 非 None）直接复用冻结 ``Line.runs``
        引用（同一 runs 列表对象跨帧复用，免每帧 Style merge）；推理块除外
        ——冻结语义（dim）与即时渲染（fg=242）不同，保持即时路径。
      - 工具块短路：直接返回 ``tool_card_lines`` 行（open 卡无
        状态行）。**不走** per-line ``_open_styled_cache``——卡片行数与输入行
        非 1:1（wrap/标题/状态），缓存键失效。
      - 其余（reasoning/content）保持原 per-line styled 引用缓存逻辑。

    Args:
        block: 聊天块。
        start: 起始 AnsiLine 下标。
        width: 文档宽度（工具卡片宽度约束；调用方传 model.width）。
        with_ids: True 时返回 ``(rows, ids)``——``ids`` 为每行的**稳定标识**
            （源 ``AnsiLine.sid``；多行产出用 ``(sid, 子行号)``；冻结/工具
            路径用固定前缀元组）。调用方据此生成稳定的调和 key：流式预览的
            尾部滑窗每帧改变行的显示位置，但行对象标识不变 → fiber 与换行
            缓存可按 key 复用（免每帧全量重渲染）。

    Returns:
        ``list[list[StyledRun]]``；``with_ids=True`` 时为
        ``(rows, ids)`` 二元组。
    """
    kind = block.kind
    cache = getattr(block, "_cached_ink_lines", None)
    if cache is not None and kind != "reasoning":
        # 冻结缓存：Line.runs 引用级复用（同一 runs 列表对象，跨帧不重建）。
        # ★ 方向4（增量提交协同）：冻结缓存即「未提交部分」（close_tool_box
        #   冻结自 committed_line_count 起；close_reasoning/close_content 关闭
        #   时 committed_line_count=0 → 未提交部分=全量）。
        # ★ BUG-69（review 方向，渲染行数超限）：start（ChatView 传入的
        #   live_start）可能被 ``_LIVE_TAIL_LINES`` 截断到 > committed_line_count
        #   ——旧实现 ``cache[0:]`` 恒从头返回（start 参数被忽略）→ 冻结尾超过
        #   截断上限时**整段未提交尾全部渲染**（_LIVE_TAIL_LINES 防御失效，
        #   大尾块每帧全量重建）；且 ChatView 行 key（``live_start + row``）与
        #   实际渲染行错位 → 调和器复用错 fiber → 换行缓存 miss。修复：按
        #   ``start - committed_line_count`` 偏移切片——start==committed_line_count
        #   （正常路径）行为不变（cache[0:]）；start 被截断时只渲染最后
        #   ``len(cache)-offset`` 行（对齐 _LIVE_TAIL_LINES 语义）。偏移恒
        #   >=0（live_start 初始为 committed_line_count，截断只增不减），
        #   max(0,...) 仅防御。
        offset = max(0, start - block.committed_line_count)
        rows = [line.runs for line in cache[offset:]]
        if with_ids:
            return rows, [("f", offset + i) for i in range(len(rows))]
        return rows
    if kind == "tool":
        # 开放工具卡：卡片行（live 仅 committed_line_count==0 发标题行——
        # 与 committed 首次提交互斥；start>0 已增量提交 → 仅主体行）。
        # ★ ToolCard React Ink 组件化（2026-08-05）：ChatView live 路径已改
        #   用 ``h(ToolCard, ...)`` 组件渲染；本分支保留供冻结缓存测试
        #   （``_block_styled_lines`` 对关闭工具块复用冻结 runs）与外部调用面。
        from src.tui.app.toolcard import tool_card_lines
        rows = tool_card_lines(block, width, start, None)
        if with_ids:
            return rows, [("t", i) for i in range(len(rows))]
        return rows
    slice_lines = block.lines[start:]
    preview_lines = getattr(block, "preview_lines", None) or []
    # ★ 方向1（open 块 styled 引用缓存）：开放块行转换结果按**行对象**缓存于
    #   block——修复前每帧 ``_to_styled_runs`` 重建全部 StyledRun 列表（新对象
    #   每帧），``_measure`` 的 ``cache[0] is styled`` 身份快路径恒 miss →
    #   每帧 O(chars) style_fingerprint + 列表比较 + 潜在重包裹（大 open 块
    #   帧成本 O(全部行)）。缓存后同 line 引用返回同一 runs 列表对象 → 身份
    #   命中 → 零重建。行对象被 block.lines 持有，dict 随 block GC 自然释放。
    open_cache = getattr(block, "_open_styled_cache", None)
    if open_cache is None:
        open_cache = {}
        block._open_styled_cache = open_cache
    out: list[list[StyledRun]] = []
    ids: list = []
    # ★ 未提交行与 committed 行同一换行真源（``wrap_line``）：修复前
    #   ``block.lines[start:]`` 中尚未增量提交的行（块被未提交工具卡夹住 /
    #   reasoning 即时渲染路径）直接交给 ink 布局 ``wrap_runs_by_width``——
    #   该函数不消费 ``AnsiLine.cont_prefix``（悬挂缩进），且词边界断点缺
    #   「半行约束」：长列表项在窄宽度下首行只剩项目符号（``•`` / ``1.``），
    #   内容顶格掉到下一行。同一行提交后（``AppModel._block_to_ink_lines`` →
    #   ``wrap_line``）恢复「标记 + 内容同行、续行对齐内容列」——流式期间
    #   显示错乱、提交瞬间跳变。此处按宽度预 wrap（与预览/提交路径同一真源），
    #   结果按行对象 + 宽度缓存（行对象稳定时跨帧零重算；续行前缀由
    #   ``wrap_line`` 按 ``cont_prefix`` 补出）。
    wrap_cache = getattr(block, "_open_wrap_cache", None)
    if wrap_cache is None:
        wrap_cache = {}
        block._open_wrap_cache = wrap_cache
    for line in slice_lines:
        entry = wrap_cache.get(line)
        if entry is not None and entry[0] == width:
            groups, group_ids = entry[1], entry[2]
        else:
            src_lines = [line]
            if width and width > 0 and line.exceeds_width(width):
                try:
                    from src.renderer.ansi.helpers import wrap_line
                    src_lines = list(wrap_line(line, width))
                except Exception:
                    src_lines = [line]
            groups = []
            group_ids = []
            for k, src_line in enumerate(src_lines):
                # 原行命中既有 styled 缓存；wrap 产物（每轮新建）只在此处转换
                runs = open_cache.get(src_line) if src_line is line else None
                if runs is None:
                    runs = _to_styled_runs(src_line)
                    if kind == "reasoning" and runs:
                        # 推理行叠加 dim 基础样式（不斜体）
                        runs = [StyledRun(r.text, (r.style or Style()).merge(_S_REASONING), r.link) for r in runs]
                    open_cache[src_line] = runs
                groups.append(runs)
                group_ids.append(
                    line.sid if len(src_lines) == 1 else (line.sid, k))
            wrap_cache[line] = (width, groups, group_ids)
        out.extend(groups)
        if with_ids:
            ids.extend(group_ids)
    # 未闭合块预览行（preview_lines 每次整体替换）——与 committed 行同样按
    # 宽度预 wrap（同一 ``wrap_line`` 真源）：修复前预览行交给 ink 布局换行，
    # 同一内容在「预览→提交」过渡时换行点可能跳变（表格/框线错位）。
    # ★ 预览 styled 缓存：键为 (AnsiLine 对象, width)。渲染层 ``LinePreviewCache``
    #   对未变化的历史行复用**同一 AnsiLine 对象**，故此处按对象身份可命中，
    #   避免每帧对整段历史预览行重做 wrap + ``_to_styled_runs``（大预览每帧
    #   O(预览行数×宽度) 的样式重建）。活动行每次为新对象（键不命中）。
    #   缓存容量有界，超限整体清空，避免预览替换导致键无限累积。
    pcache = getattr(block, "_preview_styled_cache", None)
    if pcache is None:
        pcache = {}
        block._preview_styled_cache = pcache
    elif len(pcache) > _PREVIEW_STYLED_CACHE_MAX:
        pcache.clear()
    # ★ 预览行列表级增量：流式预览每次 ``write`` 整体替换列表——
    #   - 纯追加（以上一帧列表为前缀）：复用已处理行，只处理新增行；
    #   - 头部滑窗（预览窗口达到上限后每帧右移）：复用重叠区间（旧活动行
    #     不参与复用，其内容仍可能变化），只重新处理末行与新增行。
    #   O(预览行数) 的全量样式转换降为 O(新增行)（长代码块/大表格/长段落
    #   每帧省 ~0.2-0.3ms）。缓存挂在 block（随块 GC 释放）。
    pc = getattr(block, "_preview_rows_cache", None)
    preview_rows: list = []
    preview_ids: list = []
    spans: list = []
    skip = 0
    if pc is not None and pc[1] == width and len(pc) == 5:
        prev_lines, prev_rows, prev_ids, prev_spans = pc[0], pc[2], pc[3], pc[4]
        if prev_lines is preview_lines:
            preview_rows, preview_ids, spans = prev_rows, prev_ids, prev_spans
            skip = len(preview_lines)
        elif (len(preview_lines) >= len(prev_lines)
                and all(a is b for a, b in zip(prev_lines, preview_lines))):
            preview_rows, preview_ids, spans = prev_rows, prev_ids, prev_spans
            skip = len(prev_lines)
        elif len(prev_lines) >= 2:
            from src.renderer.ansi._line_match import sliding_drop

            drop = sliding_drop(prev_lines, preview_lines, ignore_tail=True)
            if drop > 0 and len(preview_lines) >= len(prev_lines) - drop:
                reuse_end = len(prev_lines) - 1  # 旧活动行（末行）不复用
                drop_rows = sum(prev_spans[:drop])
                keep_rows = sum(prev_spans[:reuse_end])
                preview_rows = prev_rows[drop_rows:keep_rows]
                preview_ids = prev_ids[drop_rows:keep_rows]
                spans = prev_spans[drop:reuse_end]
                # 复用区间对应新列表 ``preview_lines[0 : reuse_end-drop]``
                # （prev_lines[drop:reuse_end]）——新列表须从该位置之后
                # 处理；修复前 skip=reuse_end 会跳过 ``drop`` 个未复用行，
                # 滑窗预览因此少渲染 drop 行且 ids 与行错位。
                skip = reuse_end - drop
    for line in preview_lines[skip:]:
        key = (line, width)
        entry = pcache.get(key)
        if entry is None:
            src_lines = [line]
            if width and width > 0 and line.exceeds_width(width):
                try:
                    from src.renderer.ansi.helpers import wrap_line
                    src_lines = list(wrap_line(line, width))
                except Exception:
                    src_lines = [line]
            entry = []
            for wrapped in src_lines:
                runs = _to_styled_runs(wrapped)
                if kind == "reasoning" and runs:
                    runs = [StyledRun(r.text, (r.style or Style()).merge(_S_REASONING), r.link) for r in runs]
                entry.append(runs)
            pcache[key] = entry
        preview_rows.extend(entry)
        spans.append(len(entry))
        # ids 始终维护（即使本次调用方不需要）——缓存跨调用共享：先以
        # ``with_ids=False`` 构建（如外部测试/其它调用面）后，``with_ids=True``
        # 的增量调用必须能看到完整的行标识（否则增量分支跳过旧行 → ids 缺失）。
        if len(entry) == 1:
            preview_ids.append(line.sid)
        else:
            preview_ids.extend((line.sid, k) for k in range(len(entry)))
    block._preview_rows_cache = (
        preview_lines, width, preview_rows, preview_ids, spans,
    )
    if not out:
        # 无已提交行（代码块/表格/长段落预览的常见形态）：直接复用预览列表
        # （同一对象 → 上层整帧缓存/行组缓存命中）
        out = preview_rows
        if with_ids:
            return out, preview_ids
        return out
    out.extend(preview_rows)
    if with_ids:
        ids.extend(preview_ids)
        return out, ids
    return out


# ── StaticLines：已缓存行批量发射（标准组件） ────────────────
# ★ 标准 React Ink 组件化（2026-08-05）：committed-chat 自定义 host 迁移为
#   标准组件 ``StaticLines``（``src/tui/ink/widgets/staticlines.py``）——组件树
#   表达 ``h(StaticLines, {"lines": ...})``；measure/paint + 帧前缀缓存性能
#   机制随组件迁移（host "static-lines" 注册于 staticlines 模块）。本文件
#   不再注册 host（旧 "committed-chat" 别名已彻底移除——无例外）。


def _with_stream_indicator(styled: list, width: int, sp: str) -> list:
    """为 live content 最后一行追加流式指示 spinner（BEAUTY-32）。

    截断原内容到 ``width-1``（给 spinner 留位）再追加亮青 spinner 帧——
    流式回答末尾显示动态「生成中」指示（对齐 Claude Code 末尾光标语义，
    spinner 帧比静态光标更生动）。宽度守卫：最后一行原内容可能恰好满宽，
    不截断直接追加会破坏行级 diff 宽度不变量；``width<=0``（无截断基准）
    时仅返回原行不追加 spinner（P2-5）。

    Args:
        styled: 行 StyledRun 列表（_block_styled_lines 产出）。
        width: 布局宽度（>0 时截断基准；<=0 时返回原行）。
        sp: spinner 帧字符（非空才追加）。

    Returns:
        新 StyledRun 列表（原内容截断 + spinner）；sp 为空或 width<=0
        返回原列表。
    """
    if not sp or not styled:
        return styled
    if not width or width <= 0:
        # ★ P2-5（width<=0）：无宽度上下文下无法保证「截断后追加 spinner」的
        #   行级 diff 宽度不变量（截断基准缺失，直接追加可能超宽）——仅返回
        #   原行（不追加 spinner），保持调用方渲染语义（width<=0 为防御路径，
        #   正常渲染 width>0 恒有截断基准）。
        return styled
    from src.tui.ink.helpers import truncate_runs
    sp_run = StyledRun(sp, Style(fg=45, bold=True))
    sp_w = max(0, int(getattr(sp_run, "width", 0) or 0))
    budget = max(1, width - sp_w)
    total = 0
    for r in styled:
        total += int(getattr(r, "width", 0) or 0)
    if total > budget:
        # ★ 满宽行（内容宽 + spinner 宽 > 布局宽度）：**不截断内容**——修复前
        #   无条件 ``truncate_runs(budget=width-1)`` 再追加 spinner，行满宽时
        #   截掉行末 1 列：CJK 字符宽 2 被整字删除，流式期间「最后写出的字」
        #   被 spinner 顶掉（用户看到行末少字/字被替换）。内容优先：本帧只
        #   显示原行（spinner 暂不显示），内容换行后 spinner 自然恢复。
        return styled
    runs = list(truncate_runs(styled, budget))
    runs.append(sp_run)
    return runs


class _OpenChildrenCache:
    """开放块稳定行的**行级 Line 组缓存**（流式每帧零重排版）。

    流式开放块（content/reasoning）的未提交尾/预览行每帧都要重新构建
    children——长段落/代码块/表格的预览可达 ``_LIVE_TAIL_LINES``（64）/
    ``_PREVIEW_MAX_LINES``（200）行。逐行 ``h(TEXT)`` 会让调和/测量/绘制
    每帧遍历 O(行数) 个 fiber（长代码块/大表格流式实测 ~3ms/帧）。本缓存
    做两件事：

      1. 按「行稳定标识（``AnsiLine.sid``）」缓存每行的**换行结果**
         （``tuple[Line, ...]``，宽度变化时重建）——预览窗口每帧整体滑动
         （行位置变化）时，同一源码行的 Line 对象跨帧复用，行级 diff 直接
         身份短路；
      2. 缓存整段稳定行的**列表对象**（顺序未变时返回同一 list）——批量
         宿主 ``LiveLines`` 的 props 引用稳定 → 调和器 props 恒等快路径。

    稳定行经 ``LiveLines``（批量 host，单 fiber）一次发射；活动行（末行，
    内容逐帧变化 + spinner）作为独立 TEXT。缓存键 ``(live_start, width,
    block_idx)`` 变化时整体重置；块提交/冻结时由 ``AppModel`` 显式置 None
    （与 ``_open_styled_cache`` 同生命周期）。
    """

    __slots__ = (
        "key", "groups", "group_src", "head_key", "head_element",
        "_lines_order", "_lines_obj", "_stable_src",
        "_full_key", "_full_children",
    )

    def __init__(self) -> None:
        self.key: tuple | None = None
        #: 行标识 → 换行后的 Line 组
        self.groups: dict = {}
        #: 行标识 → (runs 引用, width)（判断是否需要重排版）
        self.group_src: dict = {}
        #: 省略提示行的 omitted 值（None=无提示行）与对应 Element
        self.head_key: object = None
        self.head_element: object = None
        #: 稳定行顺序（行标识元组）与列表对象缓存
        self._lines_order: tuple | None = None
        self._lines_obj: list | None = None
        #: 稳定行增量构建缓存（``(rows, ids, stable_count, width, block_idx,
        #: live_start, order, stable_lines)``）——行列表为纯追加（同一列表 /
        #: 同一 ids 对象）时只处理新增行（流式每帧 O(新增) 而非 O(预览行数)）。
        self._stable_src: tuple | None = None
        #: 整帧 children 缓存（``(行数据, 预览引用, 宽度, 起始行, 块索引)`` →
        #: children 元组）——无活动行（如代码块/表格预览，行全在预览缓冲）
        #: 且输入引用未变的帧直接复用，免 O(行数) 的拼接与元素组装。
        self._full_key: tuple | None = None
        self._full_children: tuple | None = None

    def reset(self, key: tuple) -> None:
        """切换块/宽度/起始行：清空全部缓存（行 key 空间变化）。"""
        self.key = key
        self.groups = {}
        self.group_src = {}
        self.head_key = None
        self.head_element = None
        self._lines_order = None
        self._lines_obj = None
        self._stable_src = None
        self._full_key = None
        self._full_children = None

    def prune(self, keep: set) -> None:
        """丢弃不在当前窗口内的行（防滑窗场景 dict 无界增长）。"""
        self.groups = {k: v for k, v in self.groups.items() if k in keep}
        self.group_src = {k: v for k, v in self.group_src.items() if k in keep}

    def line_group(self, line_id, runs: list, width: int) -> tuple:
        """取（或排版）指定行的 Line 组（runs 引用 + 宽度未变则复用）。"""
        src = self.group_src.get(line_id)
        if src is not None and src[0] is runs and src[1] == width:
            return self.groups[line_id]
        group = tuple(wrap_runs_by_width(runs, width))
        self.groups[line_id] = group
        self.group_src[line_id] = (runs, width)
        return group

    def stable_lines(self, order: tuple, lines: list) -> list:
        """稳定行列表（顺序未变时返回同一 list → props 引用稳定）。"""
        if self._lines_obj is not None and self._lines_order == order:
            return self._lines_obj
        self._lines_order = order
        self._lines_obj = lines
        return lines

    def omitted(self, omitted: int, build) -> object:
        """取（或构造）截断提示行 Element（``omitted`` 值变化时重建）。"""
        if self.head_key == omitted and self.head_element is not None:
            return self.head_element
        element = build()
        self.head_key = omitted
        self.head_element = element
        return element


def _build_open_children(
    block, live_start: int, width: int, block_idx: int,
    is_live_content: bool, sp: str,
) -> tuple:
    """构建开放块行 TEXT 元素元组（OpenBlockLines use_memo 缓存计算体）。

    独立函数（use_memo lambda 内部调用）——``_block_styled_lines`` 仅在
    use_memo miss 时调用（deps 未变帧零计算，与 PERF-26 契约一致）。
    BEAUTY-32：live content 时最后一行经 ``_with_stream_indicator`` 追加
    spinner（截断防溢出）。

    ★ 行级 Element 复用（``_OpenChildrenCache``）：use_memo 在流式推进帧
    （每次 write 行数/预览变化）必然 miss，若逐行重建 Element，长未提交尾
    （最多 ``_LIVE_TAIL_LINES``/``_PREVIEW_MAX_LINES`` 行）每帧 O(行数)
    构造 + 调和——历史行内容其实未变。按 runs 身份复用后，流式帧只构造
    新增行与活动行（O(1)），无新增内容帧（spinner 推进）仅重建活动行。

    ★ P1（review）：被未关闭块夹住的开放块无法增量提交（``commit_open_block``
    的连续提交窗口约束——低层顺序不变量：``committed_lines`` 只按块顺序追加，
    乱序提交会致内容交错），未提交尾随流式增长，上层仅渲染最后
    ``_LIVE_TAIL_LINES`` 行 → 中间行在块关闭前不可见。低层「安全前缀提交」
    需重写 ``committed_lines`` 追加模型（并影响输出历史行号单调性），风险
    过高且有数据交错回归风险，故在**上层提供可感知降级**：截断时插入
    「中间 N 行省略（稍后显示）」提示行，避免误判内容丢失。
    """
    cache = getattr(block, "_open_children_cache", None)
    if not isinstance(cache, _OpenChildrenCache):
        cache = _OpenChildrenCache()
        block._open_children_cache = cache
    cache_key = (live_start, width, block_idx)
    if cache.key != cache_key:
        cache.reset(cache_key)
    # ★ 整帧复用：行数据引用未变的帧直接返回上一次 children 元组（FRAGMENT
    #   子树据此 bailout）。``preview_lines`` 由 ``take_preview_lines`` 保证
    #   「内容相同 → 同一列表对象」，故**引用**相等即内容相等（不比较列表内容，
    #   避免 O(行数) 的逐项比较）。键含 ``is_live_content`` 与 ``sp``：live
    #   content（含仅预览行阶段）末行带 spinner，spinner 帧字符变化时必须
    #   重建（修复前该路径仅在非 live content 生效，预览-only 阶段无 spinner）。
    preview_ref = getattr(block, "preview_lines", None) or []
    full_key = (
        block.lines, len(block.lines), block.committed_line_count,
        preview_ref, width, block_idx, live_start,
        is_live_content, sp,
    )
    prev = cache._full_key
    if (
        cache._full_children is not None
        and prev is not None
        and prev[0] is full_key[0]
        and prev[1] == full_key[1]
        and prev[2] == full_key[2]
        and prev[3] is full_key[3]
        and prev[4] == full_key[4]
        and prev[5] == full_key[5]
        and prev[6] == full_key[6]
        and prev[7] == full_key[7]
        and prev[8] == full_key[8]
    ):
        return cache._full_children
    rows, ids = _block_styled_lines(block, live_start, width, with_ids=True)
    n_rows = len(rows)
    children: list = []
    omitted = live_start - block.committed_line_count
    if omitted > 0:
        def _build_omitted() -> object:
            from src.tui.ink.helpers import truncate_runs
            text = f"\u2026 中间 {omitted} 行省略（本块结束后完整显示）"
            runs = truncate_runs([StyledRun(text, Style(fg=238))], max(1, width))
            return h(TEXT, {
                "key": f"chat-{block_idx}-omitted",
                "styled": list(runs),
            })

        children.append(cache.omitted(omitted, _build_omitted))
    # 活动行（live content 末行）每帧重建（内容 + spinner 逐帧变化）；其余
    # 行按**行标识**（``AnsiLine.sid``）复用 Element，并聚合为**单一
    # FRAGMENT**——行集合/顺序未变的帧 children 元组保持同一对象，调和器整棵
    # 纯 host 子树 bailout（免逐行调和）。尾部滑窗场景（代码/表格预览）行
    # 位置每帧变化但行标识稳定：Element/换行缓存按标识命中（不再每帧全量
    # 重换行）。行 key 用行标识（稳定，不随窗口滑动变化）。
    stable_count = n_rows - 1 if (is_live_content and n_rows > 0) else n_rows
    src = cache._stable_src
    reuse_prev = False
    if (
        src is not None
        and src[3] == width
        and src[4] == block_idx
        and src[5] == live_start
        and src[2] <= stable_count
        and len(ids) >= src[2]
    ):
        n_prev = src[2]
        if src[0] is rows and src[1] is ids:
            reuse_prev = True
        else:
            # ★ 行级复用不依赖 rows/ids 列表对象身份：``_block_styled_lines``
            #   每次调用都会新建 rows/ids 列表（行 runs 与 sid 仍复用），旧
            #   对象身份条件永不命中 → 开放块每帧整段重建稳定行（与增量
            #   提交缓存目标相悖）。改为比较**行标识前缀**与行 runs 对象身份
            #   （同 sid 同对象 = 该稳定行未变）。
            old_rows, old_ids = src[0], src[1]
            reuse_prev = (
                len(old_rows) >= n_prev
                and all(
                    ids[i] == old_ids[i] and rows[i] is old_rows[i]
                    for i in range(n_prev)
                )
            )
    if reuse_prev:
        # 稳定行前缀未变：复用已构建的稳定行，只处理新增行
        order = src[6]
        stable_lines = src[7]
        start = src[2]
    else:
        order = []
        stable_lines = []
        start = 0
    for i in range(start, stable_count):
        line_id = ids[i]
        group = cache.line_group(line_id, rows[i], width)
        if len(group) == 1:
            stable_lines.append(group[0])
            order.append(line_id)
        else:
            # 单行源文本被换行成多行（超宽未提交行）：子行标识用 (id, k)
            for k, line in enumerate(group):
                stable_lines.append(line)
                order.append((line_id, k))
    cache._stable_src = (
        rows, ids, stable_count, width, block_idx, live_start, order,
        stable_lines,
    )
    if order and len(cache.groups) > len(order) * 2 + 32:
        # 多行源的 order 项为 ``(line_id, k)``，groups 的键是 ``line_id``——
        # 直接 set(order) 会把多行源行从缓存删除（下一帧重新排版）。
        cache.prune({item[0] if isinstance(item, tuple) else item for item in order})
    if stable_lines:
        children.append(h(LiveLines, {
            "key": f"chat-{block_idx}-live",
            "lines": cache.stable_lines(tuple(order), stable_lines),
        }))
    for i in range(stable_count, n_rows):
        runs = rows[i]
        children.append(h(TEXT, {
            "key": f"chat-{block_idx}-active-{i - stable_count}",
            "styled": (
                _with_stream_indicator(runs, width, sp)
                if is_live_content else runs
            ),
        }))
    result = tuple(children)
    cache._full_key = full_key
    cache._full_children = result
    return result


def OpenBlockLines(props) -> object:
    """开放块行组件（PERF-26）：use_memo 缓存行 TEXT 元素列表。

    Props:
        block: 开放块（content/reasoning，非 tool）。
        width: 布局宽度（截断宽度同源）。
        live_start: 未提交尾起始行号（块内绝对行号；ChatView 已应用
            ``_LIVE_TAIL_LINES`` 截断）。
        block_idx: 块索引（行 key 前缀，与 chat_view 复合 key 语义一致）。

    Returns:
        Fragment（透明分组容器）——行 TEXT 子元素直接流入父容器布局
        （不引入额外布局盒/高度，渲染输出与 ChatView 直接逐行
        ``h(TEXT, ...)`` 完全等价）。

    ★ 性能（PERF-26）：use_memo 缓存 children（deps = ``id(block.lines)`` /
    行数 / live_start / width / block_idx）——无新增行帧（流式暂停、工具卡
    运行、动画帧）返回**同一 children 元组**（跨帧同 Element 对象）→
    reconciler ``_try_reuse_stable`` / ``_set_props`` props 引用级命中 →
    免每帧重建 64+ 行 TEXT Element（``__post_init__`` / dict 构造）+ 调和
    比较；行追加（n 变化）/ live_start / width 变化自动重建。styled runs
    引用由 ``_block_styled_lines`` 的 ``_open_styled_cache`` 保证稳定
    （同 line 对象同一 runs 列表）——同 deps 时 children 内容确定。

    ★ BEAUTY-32（2026-08-05 体验动效）：live content 流式指示——开放
    content 块（未关闭且有内容）最后一行追加时间基 spinner 帧（60Hz
    推进）。deps 含 spinner 帧字符（``sp``）——流式推进时每 0.1s 重建
    children（Element 构造开销可忽略）；非 live content 时 ``sp`` 为空串
    （常量）→ 缓存行为与修复前完全一致（PERF-26 契约保持）。
    """
    block = props["block"]
    width = props["width"]
    live_start = props["live_start"]
    block_idx = props["block_idx"]
    n = len(block.lines)
    # ★ BEAUTY-32：live content 判定（kind == content 且未关闭）。★ 流式首段
    #   内容全部在 preview_lines（未闭合段落，block.lines 为空）时同样属
    #   live content——修复前要求 n > 0 → 首段预览期间末行无 spinner。
    is_live_content = (
        block.kind == "content"
        and not block.closed
        and (n > 0 or bool(getattr(block, "preview_lines", None)))
    )
    sp = ""
    if is_live_content:
        from src.tui.app import _fx
        sp = _fx.spinner_char()
    children = use_memo(
        lambda: _build_open_children(
            block, live_start, width, block_idx, is_live_content, sp,
        ),
        # ★ P3（review）：deps 使用块/行列表**对象本身**（``_object_is`` 按
        #   引用比较）而非 ``id(...)``——``id`` 在对象被 GC 后可被新对象复用，
        #   会造成旧 children 缓存误命中。块对象与 lines/preview_lines 列表
        #   由调用方持有，引用稳定/替换语义明确。
        # ★ 问题1：deps 补 ``block.preview_lines``——预览行不进入
        #   block.lines，行数 n 不变时（如段落持续追加但 preview 行数相同）
        #   预览内容变化须使 memo 失效重建（每次替换 preview_lines 为新列表
        #   对象，引用变化即失效）。
        # ★ 行级 Element 复用：deps 补 ``is_live_content``——块关闭瞬间
        #   （closed True/False 翻转）末行的 spinner 语义变化，若 n/lines
        #   未变则 memo 会错误命中（最后一行残留 spinner）。该值仅在关闭
        #   状态翻转时变化，不影响流式帧的缓存行为。
        (block, block.lines, n, live_start, width, block_idx, sp,
         is_live_content,
         getattr(block, "preview_lines", None)),
    )
    return h(FRAGMENT, None, children)


def _ParseLine(props) -> object:
    """实时解析进度行（同位置刷新；model.parse_line 为 None 时不占行）。

    方向3（动效）：解析进度行前缀/内容呼吸色（时间基）——解析活跃时进度行
    从暗灰 242 呼吸到 252 亮灰，视觉提示「正在解析」（空闲静态保持原色）。

    方向4（动效）：前缀 ``~`` 替换为时间基 spinner（⠋⠙⠹… 60Hz 推进）——
    解析进行中更生动（与 subagent 卡片 spinner 共用语义）。

    ★ 2026-08-20（用户需求：subagent 界面打开时接收参数进度行在 subagent
    界面上面）：本组件自 ``app.py`` 迁入 ``chat_view.py``——subagent 卡片
    打开（``model.subagent_lines`` 非空）时由 ChatView 在 SubAgentCard
    **之前**渲染（进度行显示在 subagent 界面上方）；无 subagent 时由 App
    渲染在 ChatView 之后（位置与原布局一致，两处互斥不重复）。
    """
    model = props["model"]
    width = props.get("width") or 0
    line = model.parse_line
    if line is None:
        # ★ P2（review）：空状态统一返回空 TEXT（h=0 不占行），与活跃状态
        #   TEXT 类型一致——避免 BOX↔TEXT 类型切换导致 fiber 销毁重建。
        return h(TEXT, {"children": ""})
    # ★ 呼吸色：仅当解析行存在时计算（每帧一次 time_glow，0.1s 桶缓存命中；
    #   time_glow/_fx 已模块顶部导入——P3-7）
    glow = time_glow(242, 252, 8.0)
    # ★ BEAUTY-30（体验动效）：spinner 金色呼吸色（178→190 脉动，8s 周期，
    #   与解析行文本呼吸同步周期）——解析进行中 spinner 更醒目（金色提示
    #   「工具解析中」，与状态栏 parsing 阶段标签 178 同色系）。
    sp_glow = time_glow(178, 190, 8.0)
    # 时间基 spinner（解析进度行常驻 live，60Hz 渲染时平滑推进）
    # ★ 方向4：帧序列唯一真源 _fx.SPINNER_FRAMES（原内联字符串收敛）
    sp = _fx.spinner_char()
    runs = []
    first_text = True
    for r in line.runs:
        if not r.text:
            continue
        st = r.style
        # 解析行基础样式为 Style(fg=242)（apply.py _S_PARSE）——运行时替换为
        # 呼吸色（保留其他属性）；非 242 样式（防御：未来改样式）原样保留。
        if st is not None and getattr(st, "fg", None) == 242:
            st = Style(fg=glow)
        text = r.text
        # 首个文本 run 中的 `~` 前缀替换为 spinner（apply 结构：
        # ``f"  ~ {tool_names}..."``——`~` 出现在首个 run 行首前缀位）
        # ★ BUG-40（review 方向）：仅替换**行首固定前缀位**（前导空格后的
        #   第一个 `~`）——修复前 ``text.replace("~", sp, 1)`` 替换首个 run 内
        #   **第一个** `~`，工具名/参数含 `~`（如 ``~/proj``）时替换错误字符。
        # ★ P3（review 2026-08-18）：``first_text`` 在首个文本 run 处理后
        #   **无条件复位**——修复前仅匹配 ``~`` 前缀时复位，首 run 不匹配
        #   （结构变化）时标志保持 True，后续 run 行中的 ``~``（如 ``~/proj``
        #   路径）仍可能被误替换为 spinner（防御缺口，当前单 run 结构不可达）。
        if first_text:
            stripped = text.lstrip(" ")
            lead = len(text) - len(stripped)
            if stripped.startswith("~"):
                # ★ BEAUTY-30：spinner 独立金色呼吸 run（前导空格保持原样、
                #   spinner 金色、剩余文本呼吸灰）——视觉上 spinner 与文本
                #   区分（原实现整段同呼吸灰）。
                if lead > 0:
                    runs.append(StyledRun(text[:lead], st))
                runs.append(StyledRun(sp, Style(fg=sp_glow)))
                text = stripped[1:]
            first_text = False
        runs.append(StyledRun(text, st))
    # ★ 窄屏防溢出：解析进度行截断至终端宽度（不拆 CJK）——修复前多工具
    #   并行解析行（``  ~ tool1, tool2 ... 123t 12.3s``）在窄终端被自动换行
    #   拆成多行，破坏「同位置刷新」的进度行语义（视觉跳动/错乱）。
    if width and width > 0:
        from src.tui.ink.helpers import truncate_runs
        runs = truncate_runs(runs, width)
    # ★ 阶段2（标准布局容器重构）：单子 BOX 展开为直接 TEXT（父容器 Column
    #   中 fill 语义与 BOX 内 TEXT 等价，输出与重构前一致）。
    return h(TEXT, {"styled": runs})


def ChatView(props) -> object:
    """ChatView 组件：缓存已提交块 + 渲染未提交块。

    未提交块的行给**索引 key**——调和器据此复用 fiber，换行缓存才能命中
    （否则无唯一 key → 每帧重建 → 开放大块整块重包裹，流式卡顿）。

    方向② 步骤6：StaticLines（committed 静态行批量发射）use_memo 缓存——
    ``committed_lines`` 引用不变（模型无新提交）时返回同一 Element →
    reconciler 复用同一 props → host 调和跳过（免每帧重建元素）；流式
    增量提交（committed_lines 变化）时 memo 失效重算。use_memo 须在所有
    条件分支前调用（hook 顺序不变式；ChatView 仅此一个 hook，无顺序风险）。
    """
    model = props["model"]
    # ★ 截断宽度与布局宽度同源：优先用 props width（App 传入，= reconciler
    #   布局宽度），回退 model.width——修复 model.width 与实际布局宽度不一致
    #   （TTL 缓存 / resize 时序 / 默认 80）时，截断到 model.width 的行在
    #   布局按 box.w wrap，第二行只剩尾部边框字符（显示错乱）。
    width = props.get("width") or getattr(model, "width", 0)
    committed_el = use_memo(
        lambda: h(StaticLines, {"lines": model.committed_lines}),
        (model.committed_lines,),
    )
    children = []
    if model.committed_lines:
        children.append(committed_el)
    # ★ 方向5（chat_view 复合 key）：开放块行 key 用「块索引 + 行内序号」
    #   复合（修复前 ``chat-{line_idx}`` 位置索引——流式追加使行号前移导致
    #   已渲染行重建）；block_idx = 块在 model.blocks 中的索引（块只追加、
    #   索引稳定）；row_in_block = 块内行号（已提交行不参与开放块渲染，
    #   未提交尾从 committed_line_count 起行号稳定）→ 流式追加新行时已渲染
    #   行 key 不变，调和器复用 fiber。
    # ★ 性能（PERF-24）：避免每帧 ``model.blocks[model.committed_count:]``
    #   切片分配——改用索引循环（块数量少，range 遍历成本更低；切片仅
    #   在 committed_count 处截断，逐索引跳过即可）。
    for block_idx in range(model.committed_count, len(model.blocks)):
        block = model.blocks[block_idx]
        # 卡片角色头（live 路径）：块尚未有任何增量提交（committed_line_count
        # == 0）时在正文行前发射——已提交的头在 committed_lines 中，此处不再
        # 重复（互斥）。头独立 key ``chat-{block_idx}-h``（不与整数行号冲突）。
        # ★ BEAUTY-27：live=True（每帧渲染路径）——推理头 spinner/呼吸生效；
        #   提交路径（模型 _card_lines）默认 live=False 回退静态 💭（防历史
        #   冻结随机 spinner 帧）。
        if block.committed_line_count == 0:
            header_line = _role_header_line(block, width, live=True)
            if header_line is not None:
                children.append(h(TEXT, {
                    "key": f"chat-{block_idx}-h",
                    "styled": header_line.runs,
                }))
        # 开放块只渲染未提交尾（已增量提交的行在缓存中，不再重建）
        # ★ 方向D 步骤14 + PERF-7（live 尾部截断）：content/reasoning 块被
        #   未提交工具卡夹住（无法增量提交）时未提交尾随流式增长——仅渲染
        #   最后 ``_LIVE_TAIL_LINES`` 行（中间行块关闭提交时经 committed_lines
        #   完整显示，非全屏流动模型无视觉跳变）；工具卡不截断（标题行渲染
        #   依赖 start==0）。
        # ★ BUG-41（review 方向，性能）：行 key 用**块内绝对行号**（修复前
        #   ``row_in_block`` 从 committed_line_count 起重新编号——块被增量提交
        #   N 行后，旧 ``chat-{i}-0`` 的 fiber 改渲染绝对行号 N → 换行缓存/style
        #   缓存全部 miss，流式期间每帧重包裹）。绝对行号 key 在流式追加时保持
        #   稳定（已渲染行 key 不变，调和器复用 fiber；仅新增行创建新 fiber）。
        live_start = block.committed_line_count
        if block.kind != "tool" and len(block.lines) - live_start > _LIVE_TAIL_LINES:
            live_start = len(block.lines) - _LIVE_TAIL_LINES
        # ★ ToolCard React Ink 组件化（2026-08-05）：工具块 live 渲染为单个
        #   ToolCard 组件（内部 Column + TEXT 行，行 key ``tool-{i}``）——替代
        #   原逐行 ``h(TEXT, {"styled": runs})``。组件 key 用块索引（稳定），
        #   流式追加输出时组件 fiber 复用（内部行按索引复用 + 新增行创建）。
        if block.kind == "tool":
            children.append(h(ToolCard, {
                "key": f"chat-{block_idx}-tool",
                "block": block,
                "width": width,
                "start": live_start,
            }))
            continue
        # ★ 性能（PERF-26）：open 块行经 ``OpenBlockLines`` 独立组件渲染
        #   （内部 use_memo 缓存行 TEXT 元素列表，deps = 行数/起始/宽度/块索引）
        #   ——无新增行帧（流式暂停/工具卡运行等）复用同一 children 元组，
        #   reconciler props 引用级命中 → 免每帧重建 64+ 行 Element + 调和
        #   比较（大 open 块场景 ~1.45ms → ~0.9ms）。组件 key 用块索引（稳定，
        #   与 ToolCard 同模式）；Fragment 透明分组不引入额外布局盒。
        children.append(h(OpenBlockLines, {
            "key": f"chat-{block_idx}-open",
            "block": block,
            "width": width,
            "live_start": live_start,
            "block_idx": block_idx,
        }))
    # 子代理活动卡片（并入消息流，对齐 Claude Code）：subagent_lines 为
    # _subagent_render 产出的树图 Line 行（无边框/无 emoji 图标），经标准组件
    # SubAgentCard 渲染（内部 use_memo 缓存——引用不变帧零重建；组件卸载
    # 由 subagent_lines 空/非空自动驱动，不占 ChatView hook 槽位）。
    # ★ 2026-08-20（用户需求：subagent 界面打开时接收参数进度行在 subagent
    #   界面上面）：subagent 卡片打开时，工具参数接收进度行（_ParseLine /
    #   model.parse_line）在 SubAgentCard **之前**渲染——进度行显示在 subagent
    #   界面上方；无 subagent 时进度行由 App 渲染在 ChatView 之后（原位置，
    #   两处互斥不重复）。
    if model.subagent_lines:
        if getattr(model, "parse_line", None) is not None:
            children.append(h(_ParseLine, {"model": model, "width": width}))
        children.append(h(SubAgentCard, {
            "key": "subagent-cards",
            "lines": model.subagent_lines,
            "width": width,
        }))
    # ★ 空状态欢迎提示（2026-08-05 美化 + BEAUTY-25）：聊天区无任何内容
    #   （启动/清屏后）时显示欢迎引导行——避免空白聊天区的冷启动感。
    #   ★ BEAUTY-25（体验动效）：活跃期（status_active——模型已配置且流式/
    #   工具执行中）✦ 图标时间基呼吸（渲染循环已推进，零额外成本）；空闲期
    #   回退静态单例（CPU ~0）。
    if not children:
        children.extend(_welcome_elements(model, width))
    # ★ 阶段2（标准布局容器重构）：BOX(None) → Column（默认 flexDirection=
    #   column，输出与重构前一致；committed-chat host 子节点不受容器 type
    #   变化影响——容器仍是 "box" host）。
    return h(Column, None, children)


__all__ = ["ChatView"]
