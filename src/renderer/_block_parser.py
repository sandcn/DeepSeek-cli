"""_block_parser — RegexFreeBlockParser：无正则块级递归下降解析器。

从 `recursive_parser.py`（2277 行）提取的 RegexFreeBlockParser 类。
职责：将 Markdown 文本解析为 Token 流（块级扫描 + 内联委托）。
"""

from __future__ import annotations

from typing import Any, Callable

import logging
import string
_logger = logging.getLogger(__name__)

from ._utils import (
    _get_fence_info, parse_highlight_lines, parse_linenos, parse_lineno_options,
    decode_html_entities,
)
from .types import Token, TokenType, RenderContext
from ._table_utils import (
    _is_table_row, _is_table_data_row, _is_table_separator,
    _parse_table_row, _parse_table_alignments, _normalize_table_cells,
    parse_borderless_table,
    _is_grid_table_border, _is_grid_table_row, parse_grid_table,
    _is_dashed_separator, _is_multiline_border, _is_multiline_separator,
    parse_dashed_table, parse_multiline_table,
)
from ._block_helpers import (
    _is_empty_line, _strip_left, _rstrip_line,
    _is_only_chars,
    _BLOCK_HTML_TAGS, _VOID_HTML_TAGS,
    _is_blockquote_line, _get_blockquote_text, _split_blockquote,
    _is_code_fence_line,
    _rstrip_trailing_hashes,
    _front_matter_delim, _front_matter_format, _is_front_matter_close,
)
from ._block_parser_state import (
    _State, _ADMONITION_TYPES, _HTML_HEADING_LEVELS, _DISPLAY_MATH_ENVS,
)
from ._block_parser_stream import _BlockParserStreamMixin
from ._inline_links import normalize_ref_label
from ._html_attrs import parse_open_tag


#: 链接定义「下一行标题」中的可转义字符（CommonMark：任意 ASCII 标点）
_REF_TITLE_ESCAPABLE: frozenset[str] = frozenset(string.punctuation)

#: 围栏 / 块定界符「行」判定的探测长度上限：结束围栏行（`` ``` `` / `~~~`）与
#: 块定界行（``$$`` / ``\]``）必然极短（其后仅允许空白 / 语言属性串），超长活动
#: 行不可能是它们——直接按内容处理，免每帧对其 ``strip()`` + 扫描的 O(长度) 开销。
_FENCE_LINE_MAX_PROBE = 64


def _is_json_object(text: str) -> bool:
    """文本是否为合法 JSON 对象（JSON Front Matter 内容校验）。"""
    try:
        import json
        return isinstance(json.loads(text), dict)
    except Exception:
        return False


def _has_top_level_double_dollar(text: str) -> bool:
    """文本顶层（花括号外、非转义）是否含 ``$$``。

    用于单行显示数学判定：``$$x$$ and $$y$$`` 的中间 ``$$`` 是第二个公式的
    开头，不能把整行包成一个显示块；而 ``$$\\text{a $$ b}$$`` 的 ``$$`` 位于
    ``\\text{...}`` 花括号内，属于公式内容。
    """
    depth = 0
    i = 0
    n = len(text)
    while i < n - 1:
        ch = text[i]
        if ch == '\\':
            i += 2
            continue
        if ch == '{':
            depth += 1
        elif ch == '}':
            if depth > 0:
                depth -= 1
        elif ch == '$' and text[i + 1] == '$' and depth == 0:
            return True
        i += 1
    return False


def _match_display_env(stripped: str) -> tuple[str, str] | None:
    """行首是否为 KaTeX auto-render 显示环境（``\\begin{align}`` 等）。

    Returns:
        ``(环境名, 结束标记)``；非显示环境返回 ``None``。
    """
    if not stripped.startswith("\\begin{"):
        return None
    close = stripped.find("}", 8)
    if close < 0:
        return None
    env = stripped[7:close]
    if env not in _DISPLAY_MATH_ENVS:
        return None
    return env, "\\end{" + env + "}"


def _parse_admonition_marker(text: str) -> tuple[str, str, bool, bool] | None:
    """解析引用风格告示标记 ``[!TYPE][+|-] [标题]``。

    Returns:
        ``(type, head_text, collapsible, collapsed)``；不是合法告示标记时
        ``None``。Obsidian callout 折叠语法：``-`` 折叠、``+`` 展开（紧贴
        ``]``，其后的文本为标题）。后两种状态供渲染层选择 ``▸`` / ``▾``。
    """
    s = text.strip()
    if not (s.startswith('[') and len(s) > 2 and s[1] == '!'):
        return None
    end = s.find(']')
    if end <= 2:
        return None
    atype = s[2:end].upper()
    if atype not in _ADMONITION_TYPES:
        return None
    rest = s[end + 1:]
    collapsible = False
    collapsed = False
    if rest[:1] in ('+', '-'):
        collapsible = True
        collapsed = rest[0] == '-'
        rest = rest[1:]
    return atype, rest.strip(), collapsible, collapsed


def _parse_example_marker(stripped: str) -> tuple[str, int] | None:
    """解析 Pandoc example list 标记 ``(@)`` / ``(@label)``。

    返回 ``(label, close_index)``（``close_index`` 为 ``)`` 的下标）；标记
    后必须跟空白（CommonMark 列表标记语义），否则不是 example 列表项。
    供 ``_try_example_item`` / ``_is_list_item_start`` / ``_starts_new_block``
    共用，保证三处判定一致。
    """
    if not stripped.startswith('(@'):
        return None
    close = stripped.find(')', 2, 66)
    if close < 0:
        return None
    label = stripped[2:close]
    if label:
        if not label[0].isalnum():
            return None
        if any(not (ch.isalnum() or ch in '-_') for ch in label):
            return None
    if close + 1 >= len(stripped) or stripped[close + 1] not in ' \t':
        return None
    return label, close


def _is_list_item_start(stripped: str) -> bool:
    """剥离缩进后的行是否为列表项起始（``- x`` / ``1. x`` / ``1) x`` /
    ``(@) x`` / Pandoc 自动编号 ``#. x``）。

    仅供「空行后列表上下文是否延续」的快速判定使用（不构造列表参数、
    不修改状态）——与 ``_try_ul_item`` / ``_try_ol_item`` /
    ``_try_example_item`` 的起始条件一致。
    """
    if not stripped:
        return False
    first = stripped[0]
    if first in '-*+' and len(stripped) > 1 and stripped[1] in ' \t':
        return True
    if first == '(' and _parse_example_marker(stripped) is not None:
        return True
    # Pandoc 自动编号有序列表标记 ``#.`` / ``#)``（标记后须跟空白）
    if (first == '#' and len(stripped) > 2
            and stripped[1] in '.)' and stripped[2] in ' \t'):
        return True
    if not first.isdigit():
        return False
    i = 1
    n = len(stripped)
    while i < n and stripped[i].isdigit():
        i += 1
    return (i + 1 < n and stripped[i] in '.)'
            and stripped[i + 1] in ' \t')


def _strip_marker_spaces(rest: str) -> str:
    """剥离列表标记后的空白（CommonMark：1~4 个空白属标记宽度）。

    ``rest`` 为标记字符之后、未裁剪的剩余文本（含全部前导空白）。规则：

      - 前导空白 0 个：原样返回（调用方已保证标记后至少一个空白）；
      - 1~4 个：全部视为标记宽度剥掉（``-   wide`` 的内容是 ``wide``）；
      - ≥5 个：仅有 1 个属标记宽度，其余属内容（``-     code`` 是列表项内的
        缩进代码块，内容为 ``    code``）。

    修复前 ``content[2:]`` 固定剥掉「标记字符 + 1 个空白」，``-   wide space``
    渲染为 ``•   wide space``（多出 2 个空格）。
    """
    n = 0
    length = len(rest)
    while n < length and rest[n] in ' \t':
        n += 1
    if n <= 4:
        return rest[n:]
    return rest[1:]


# ═══════════════════════════════════════════════════════════
# RegexFreeBlockParser — 无正则的块级递归下降解析器
# ═══════════════════════════════════════════════════════════


class RegexFreeBlockParser(_BlockParserStreamMixin):
    """真正无正则的递归下降块级 Markdown 解析器。

    所有块级语法检测通过字符级扫描完成，无任何正则表达式。
    引用块通过剥离 > 前缀后递归解析实现嵌套。

    状态机：
      NORMAL → 按优先级检测各块级语法
      CODE_FENCE → 代码 fence 块内
      MATH_BLOCK → $$ 数学块内
      DISPLAY_MATH_BLOCK → \\[ 显示数学块内
      MERMAID_BLOCK → Mermaid 块内
      DETAILS_BLOCK → <details> 块内
      INDENTED_CODE → 缩进代码块内
      HTML_BLOCK → HTML 块内
      TABLE_ACTIVE → 表格行解析中
    """

    _MAX_BUFFER_SIZE = 1_000_000

    #: 超长活动行「延迟拼接」的启用阈值（字符）：未消费尾部（缓冲 + 待合并
    #: 分块）超过该长度后，后续**无换行**增量先累积到分块列表，累计达
    #: ``_TAIL_JOIN_STEP`` 才并入主缓冲。此前的 ``self._buffer += text`` 在
    #: 超长未换行单行（minified JSON / base64 / 长段落，数十万字符）下每帧
    #: 复制整个缓冲，累计 O(n²)（800k 字符单行实测 3.9s）。短于此阈值的行
    #: 行为完全不变（逐帧拼接，成本可忽略）。
    _TAIL_LAG_MIN = 16_384

    #: 延迟拼接的合并步长（字符）：待合并分块累计到该长度才并入主缓冲——
    #: 合并次数 ~ 尾部长度 / 步长，单次 O(缓冲长) 摊销后总成本与长度线性；
    #: 同时决定预览相对最新内容的**最大滞后**（≤ 该步长，提交/闭合前必合并，
    #: 内容不丢）。
    _TAIL_JOIN_STEP = 512

    _PREVIEW_CODE_LINES_MAX = 4000
    """代码类块预览缓冲的行数上限（超出丢弃最旧行，见 ``_emit_code_line``）。"""

    def __init__(self, ctx: RenderContext | None = None):
        self._ctx = ctx if ctx is not None else RenderContext()
        self._buffer = ""
        #: 未换行尾部的**待合并分块**（延迟拼接，见 ``_TAIL_LAG_MIN``）——
        #: 逻辑缓冲 = ``self._buffer`` + ``"".join(self._tail_parts)``；
        #: ``self._tail_len`` 为其长度缓存（免每帧 join 求长度）。
        self._tail_parts: list[str] = []
        self._tail_len = 0
        self._state = _State.NORMAL
        # 必须在 _reset_normal_state 之前初始化列表状态变量和表格缓冲
        self._list_indents: list[int] = []
        self._table_rows: list[list[str]] = []
        self._table_alignments: list[str] = []
        self._table_pending_rows: list[str] = []
        # 流式表格缓冲是否来自引用块（引用内候选同样按
        # ``parse_borderless_table`` 的强结构判定容错建表）
        self._table_pending_bq: bool = False
        # Grid table（Pandoc ``+---+``）收集缓冲（None = 未在收集）
        self._grid_lines: list[str] | None = None
        #: Grid table 收集时所在的引用块深度（>0 时提交的 TABLE token 补引用前缀）
        self._grid_bq_depth: int = 0
        # Pandoc simple table 收集状态 (header_lines, sep_line, rows)（None = 未收集）
        self._dashed: tuple | None = None
        # Pandoc multiline table 收集状态：
        #   ``_multiline_top`` 为顶边框行（None = 未收集）；
        #   ``_multiline_header`` / ``_multiline_sep`` / ``_multiline_body``
        #   分别为表头行 / 列段分隔行 / 正文行。
        self._multiline_top: str | None = None
        self._multiline_header: list[str] = []
        self._multiline_sep: str | None = None
        self._multiline_body: list[str] = []
        # 定义列表续行缓冲
        self._def_cont_buffer: list[str] = []
        #: Pandoc 自动编号列表（``#.`` / ``#)``）按缩进层级的下一编号：
        #: ``{缩进列数: 下一个编号}``。嵌套列表各自从 1 开始；显式编号项为
        #: **同一缩进层级**的后续自动编号提供起点；列表上下文结束时清空。
        self._auto_numbers: dict[int, int] = {}
        # Pandoc line block 收集缓冲（``| 行内容``，无内部 pipe）
        self._line_block_rows: list[str] = []
        self._reset_normal_state()

        # 多行块状态
        self._block_fence_char: str = ''
        self._block_fence_len: int = 0
        self._block_lang: str = 'text'
        self._block_attrs: str = ''
        self._block_title: str = ''
        self._block_lines: list[str] = []
        # 代码类块（CODE_FENCE/INDENTED_CODE）已发射行的预览缓冲——
        # 代码行经 CODE_LINE 即时 emit（不进 _block_lines），单独记录供
        # 流式预览整块重渲染。
        self._preview_code_lines: list[str] = []
        # 预览缓冲因上限被丢弃的行数（省略提示需计入，见 _emit_code_line）
        self._preview_code_dropped: int = 0
        # 缩进代码块内「暂存的空行数」：空行仅在后续仍有缩进内容时才作为
        # 块内空行补发，块结束（尾随空行）时丢弃（CommonMark：尾随空行不计入）。
        self._indented_code_pending_blanks: int = 0
        # 缩进代码块的缩进剥离量（字符数）：默认 4（CommonMark）；列表项上下文
        # 中的缩进代码块为「列表内容列 + 4」（``- a\\n\\n      code`` 的内容是
        # ``code`` 而非 ``  code``），由 ``_start_indented_code`` 按上下文计算。
        self._indented_code_pad: int = 4
        self._block_html_tag: str = ''
        # KaTeX auto-render 显示环境的结束标记（``\end{align}`` 等）；
        # ``None`` 表示当前数学块由 ``$$`` / ``\[`` 定界（见 _DISPLAY_MATH_ENVS）
        self._math_env_end: str | None = None
        # ``<pre>`` 块语言（``class="language-x"`` 推断；进入块时重置）
        self._html_pre_lang: str = ''
        # 当前 HTML 块的开标签属性（``<ol start="3">`` 等结构化收集阶段使用）
        self._html_block_attrs: dict = {}
        self._block_nested_fence: int = 0
        self._block_div_type: str = ''
        #: fenced div 的属性块（``::: {.warning #id}`` → ``{"classes": [...],
        #: "id": ..., "attrs": {...}}``；无属性为空 dict）。渲染层可据此扩展。
        self._block_div_attrs: dict = {}
        #: fenced div 头文本（``::: note Title`` 的 ``Title``；属性形式的
        #: ``title="..."`` 同样写入）——关闭 Token 用它渲染容器头，避免标题
        #: 只存在于 OPEN Token、提交路径丢失。
        self._block_div_head_text: str = ''
        #: fenced div 嵌套深度（1 = 最外层；``:::`` 关闭行使深度递减、归零即
        #: 关闭外层容器；``::: type`` 开启行使深度递增，内层容器作为正文交给
        #: 子解析器递归处理）。
        self._block_div_depth: int = 0
        #: 嵌套 fenced div 的开启栅栏长度栈（栈顶 = 最内层容器的冒号数）。
        #: Pandoc：闭合栅栏长度须 >= 被关闭容器的开启栅栏长度；栈支持
        #: ``:::: outer`` / ``::: inner`` 这类「内外层栅栏长度不同」的嵌套。
        self._block_div_fence_stack: list[int] = []

        # 列表状态
        # _list_indents 已在 _reset_normal_state 之前初始化

        # 引用块状态
        self._bq_active: bool = False
        self._bq_depth_stack: list[int] = []
        self._bq_in_recursion: int = 0
        self._pending_lines: list[str] = []
        #: 段落缓冲的**原始行**（保留行首缩进，供 Pandoc simple table 表头按
        #: 分隔行列位置切分；普通段落渲染仍使用去掉 ≤3 空格的 ``_pending_lines``）。
        #: 仅与 ``_pending_lines`` 等长时可信（其它路径修改 pending 后自动回退）。
        self._pending_raw_lines: list[str] = []

        #: 待定段落后面的 Pandoc 独立属性块行（``{.cls #id key=val}``）：
        #: 属性属于该段落（显示上不可见），随 PARAGRAPH token 的 meta 携带。
        self._pending_para_attrs: dict | None = None

        #: 当前段落内**未闭合的行内代码**反引号 run 长度（0 = 不在代码段内）。
        #: 用于判定行尾双空格 / 反斜杠是否为硬换行——CommonMark：代码段内的
        #: 行尾不构成硬换行（`` `foo  `` + 换行 + `` bar` `` 的双空格属代码
        #: 内容）。由 ``_handle_paragraph_line`` 逐行增量维护。
        self._para_code_ticks: int = 0

        # Admonition
        self._in_admonition: bool = False
        self._admonition_type: str = ''
        # Fenced 告示（``!!! type "title"`` / ``??? type``）
        self._adm_title: str = ''
        self._adm_collapsible: bool = False
        #: 可折叠告示的初始折叠状态（``???`` / ``> [!TYPE]-`` 为折叠，
        #: ``> [!TYPE]+`` 为展开）——渲染层选择 ``▸`` / ``▾`` 指示符。
        self._adm_collapsed: bool = False
        # 引用风格告示（``> [!TYPE] 文本``）中与 ``[!TYPE]`` 同行的文本——
        # 渲染为头部标题；正文行另存 ``_block_lines``（不再把首行当标题）。
        self._adm_head_text: str = ''
        #: 告示标记行自身的引用嵌套深度（嵌套引用中的告示：正文行需剥离
        #: 同等层数的 ``>`` 前缀，避免正文被误渲染为引用块）。
        self._adm_depth: int = 1
        #: Fenced 告示正文中**已收集但尚未定性**的尾部空行数：空行可能是
        #: 正文多段分隔（后续仍是缩进行 → 补发为正文空行），也可能是块结束
        #: 后的分段空行（后续非缩进行 → 转为块后的 ``EMPTY_LINE``）。修复前
        #: 空行一律并入正文、块结束时又被裁掉，导致告示与后续段落粘连。
        self._adm_pending_blanks: int = 0

        # 脚注定义
        self._pending_fn_def: str | None = None
        # 脚注续段待定状态是否跨过空行（GFM 多段落脚注：空行后缩进仍属正文）
        self._pending_fn_blank: bool = False

        # 参考式链接定义的多行标题待定（CommonMark：标题可写在 URL 的**下一
        # 行**、缩进 ≤3 空格并以引号/括号定界）。记录 ref_id，下一行若为标题
        # 行则补全 ref_map、不再作为正文输出（修复前标题行泄漏为段落文本）。
        self._pending_ref_title: str | None = None
        # 参考式链接定义的「URL 在下一行」待定（``[id]:`` 独占一行）——
        # 下一行为缩进 URL（可带同行标题）时补全 ref_map；若下一行不是 URL，
        # 则把暂存的原定义行按段落输出（不静默丢弃）。
        self._pending_ref_def: str | None = None
        self._pending_ref_def_text: str = ""

        # Details 块状态
        self._details_depth: int = 0
        self._details_summary: str = ''
        self._details_open_emitted: bool = False
        # ``<details open>``：默认展开（渲染层据此选 ▼/▶ 图标）
        self._details_open: bool = False

        # 自动关闭 fence 连续匹配计数器（降低误判）
        self._auto_close_streak: int = 0
        # 自动关闭 fence 连续匹配行的结构类型集合（要求结构多样，避免
        # 代码块内连续同类型行——如多行 ``# 注释``——被误判为 Markdown）
        self._auto_close_kinds: set[str] = set()
        # 当前代码块内是否出现过「普通内容行」（非空、非块级结构、或缩进行）
        # ——出现过即放弃后续自动关闭（块内含真实代码内容，不再是「纯
        # Markdown 块漏写闭合围栏」的形态），降低误截断；每个代码块开始时重置。
        self._code_content_seen: bool = False

        # 每个 handler 独立的降级计数器，避免跨 handler 污染
        self._silent_downgrade_count: dict[str, int] = {}

        # 上一个 emit 的 TokenType（用于列表续行检测等需要前后文感知的场景）
        self._last_token_type: TokenType | None = None
        # 上一个 LIST_ITEM 的缩进量（用于续行缩进匹配）
        self._last_list_indent: int = -1
        # 上一个 LIST_ITEM 的内容起始列（= indent + marker宽度）
        self._last_list_content_col: int = -1
        # 上一个 LIST_ITEM 的**标记显示宽度**（无序 ``• `` = 2、有序 ``12. `` = 4）
        # ——渲染层据此把续行/嵌套块对齐到内容起始列（见 ``list_content_prefix``）。
        self._last_list_marker_width: int = 2
        # 列表项内块级内容（嵌套代码块/引用/表格/子列表）的收集缓冲：
        #   ``_list_block_active`` 表示正在收集缩进行；``_list_block_indent``
        #   为该块统一的剥离列宽；``_list_block_lines`` 为剥离后的原始行。
        self._list_block_active: bool = False
        self._list_block_indent: int = 0
        self._list_block_lines: list[str] = []
        #: 列表项内块级容器的**标记行元数据**（bullet/number/depth/宽度）：
        #: 容器本身体现在缩进块中，但列表项标记（``•`` / ``1.``）仍须显示
        #: ——提交时先发射一个空内容 LIST_ITEM，预览时据此补标记行。
        self._list_block_marker: dict | None = None

        # 标题 ID 去重字典
        self._used_heading_ids: dict[str, int] = {}

        # Pandoc example list（``(@)`` / ``(@label)``）：编号序列与标签映射。
        # ``(@)`` 与首次出现的 ``(@label)`` 依次分配下一个编号；同一标签再次
        # 出现沿用原编号（Pandoc 语义：标签是稳定引用）。预览只读、不推进。
        self._example_numbers: dict[str, int] = {}
        self._example_next: int = 1

        # ── Front Matter（文档头元信息块）──
        #   _doc_started：文档是否已开始（首个非空行后置 True）——Front Matter
        #   仅在文档最开头识别；
        #   _pending_fm：待定启始定界符（首行 ``---``/``+++``/``{`` 先暂存，
        #   下一行非空才确认为 Front Matter，空行则回退为分隔线/段落）。
        self._doc_started: bool = False
        self._pending_fm: str | None = None
        self._fm_delim: str = ''
        self._fm_lines: list[str] = []

        # 上一个实际发射的 Token 类型（跨 feed 保留）——表格表注判定用。
        self._prev_emitted_type: TokenType | None = None

        # ── 预扫描（``_prescan_refs``）的块状态跟踪 ──
        #   参考链接/脚注定义预扫描必须跳过代码块 / 数学块内容（否则代码里的
        #   ``[1]: url`` / ``[^n]: text`` 会被登记进 ctx.ref_map / fn_map，
        #   正文解析成链接/脚注且文末多出附录）。字段跨 feed 保留。
        self._prescan_fence: tuple[str, int] | None = None
        self._prescan_math: str | None = None
        self._prescan_indented: bool = False
        self._prescan_prev_blank: bool = True

        # Pandoc **前置表注**（``Table: 说明`` 位于表格上方）：暂存文本，下一
        # 行开始表格时随 TABLE 一起发射；否则按普通段落输出（不丢内容）。
        # 仅接受 ``Table:`` / ``Table caption:`` / ``表:`` / ``表注:`` 前缀——
        # ``: 说明`` 与定义列表冲突，仍只支持后置形式。
        self._pending_table_caption: str | None = None

        # HTML 块原始行缓冲（``<table>`` 等结构化标签的整体解析用）。
        self._html_lines: list[str] = []
        # HTML 块内同名标签的当前嵌套深度（起始标签计 1，内层 ``</tag>``
        # 只减到 1，不结束块）。
        self._html_depth: int = 0

        # 子解析递归深度（details/fenced div 正文的嵌套块解析）。
        self._sub_parse_depth: int = 0

        # 活动行「完整行」子解析兜底缓存（见 ``_preview_block_start_fallback``）：
        # key = stripped 行文本 → 预览 Token 列表 / None（有界，满则清空）。
        self._preview_line_cache: dict = {}
        # 活动行兜底解析的节流状态：(上次行文本, 上次结果)（见方法体）。
        self._preview_line_throttle: tuple | None = None

    def _reset_normal_state(self):
        """重置 NORMAL 状态变量。"""
        self._pending_lines = []
        self._pending_raw_lines = []
        self._pending_para_attrs = None
        self._table_pending_rows.clear()
        self._table_pending_bq = False
        self._grid_lines = None
        self._grid_bq_depth = 0
        self._dashed = None
        self._multiline_top = None
        self._multiline_header = []
        self._multiline_sep = None
        self._multiline_body = []
        self._in_admonition = False
        self._admonition_type = ''
        self._adm_head_text = ''
        self._adm_depth = 1
        self._adm_collapsible = False
        self._adm_collapsed = False
        self._adm_pending_blanks = 0
        self._pending_fn_def = None
        self._pending_ref_title = None
        self._pending_ref_def = None
        self._pending_ref_def_text = ""
        self._def_cont_buffer.clear()
        self._line_block_rows.clear()
        self._list_indents.clear()
        self._list_block_marker = None
        self._auto_numbers.clear()
        self._block_div_head_text = ''

    # ═══════════════════════════════════════════════════════════
    # 公共接口
    # ═══════════════════════════════════════════════════════════

    @property
    def list_block_active(self) -> bool:
        """是否正在收集列表项内的块级容器（流式预览据此渲染缩进块）。"""
        return self._list_block_active

    @property
    def bq_depth(self) -> int:
        """当前引用块嵌套深度（0 = 不在引用块内；流式预览补前缀用）。"""
        if self._bq_active and self._bq_depth_stack:
            return max(0, self._bq_depth_stack[-1])
        return 0

    def feed(self, text: str) -> list[Token]:
        """输入文本片段，返回已解析的 Token。"""
        tokens: list[Token] = []
        if not text:
            return tokens
        # ★ 超长活动行的无换行增量：延迟拼接（见 ``_TAIL_LAG_MIN``）——
        #   超长未换行尾部下 ``self._buffer += text`` 每帧复制整个缓冲，
        #   累计 O(n²)。无换行 ⟹ 无完整行可解析（``_prescan_refs`` 亦无完整
        #   行可扫）⟹ 可安全延后合并；预览滞后 ≤ ``_TAIL_JOIN_STEP``，
        #   换行/提交/``flush`` 前必先合并（内容不丢）。
        if ('\n' not in text
                and len(self._buffer) + self._tail_len >= self._TAIL_LAG_MIN):
            self._append_tail(text)
            self._consume_oversized_buffer(tokens)
            self._silent_downgrade_count.clear()
            return tokens
        self._merge_tail()
        # 追加前的缓冲长度（下次找换行的起点；feed 开始时缓冲**不含换行**——
        # 上一次 feed 的逐行循环已消费全部完整行，见循环退出条件）。
        prev_len = len(self._buffer)
        self._buffer += text

        # 预扫描参考链接和脚注（仅新增区域的完整行；见 ``_prescan_refs``）
        self._prescan_refs(prev_len)

        # 逐行处理（从 ``prev_len`` 起找换行——缓冲前段无换行，避免超长未换行
        # 活动行下每帧 O(缓冲长) 的全缓冲扫描，累计 O(n²)）
        search_from = prev_len
        while True:
            idx = self._buffer.find('\n', search_from)
            if idx == -1:
                break
            line = self._buffer[:idx + 1]
            self._buffer = self._buffer[idx + 1:]
            # 切片后新缓冲的已扫描前缀（不含已消费行）仍需找后续换行 →
            # 从 0 起（后续 find 各自只扫到下一个换行，总体 O(新增文本)）
            search_from = 0

            _pre_bq_depth = (self._bq_depth_stack[-1]
                             if (self._bq_active and self._bq_depth_stack) else 0)
            _before = len(tokens)
            try:
                if self._state != _State.NORMAL:
                    self._feed_block_line(line, tokens)
                else:
                    self._parse_normal_line(line, tokens)
            except Exception:
                # ★ 修复（跨 chunk 内容丢失）：异常行不再清空整段缓冲
                #   （``self._buffer``）——已从缓冲切出的当前行降级为段落内容，
                #   后续行继续处理，避免单行解析异常丢弃整段未处理输入。
                _logger.debug("行处理异常，降级为段落并继续", exc_info=True)
                self._state = _State.NORMAL
                try:
                    self._handle_paragraph_line(line, tokens)
                except Exception:
                    _logger.debug("异常行降级段落失败", exc_info=True)
            if tokens:
                self._prev_emitted_type = tokens[-1].type
            # 引用块内的块级元素（代码/数学/表格/列表…）统一标记引用深度，
            # 渲染层据此补 ``│`` 前缀。用**处理前**的引用深度——引用内块在
            # 触发引用关闭的行（如空行）收尾时 emit，处理后的深度已归零。
            if _pre_bq_depth > 0:
                self._mark_bq_depth(tokens, _before, _pre_bq_depth)

        # ★ 超长无换行尾部安全消化（替代原「裁剪一半 + 重置状态」）：
        #   逐行循环只消费含 \n 的完整行，循环结束后残留的是模型正在输出的
        #   未换行尾部；单行超限（> _MAX_BUFFER_SIZE）时按当前状态作为一行
        #   完整消化——不丢内容。原实现在此处裁剪缓冲一半并
        #   ``_reset_for_buffer_trim``（丢弃未处理内容 + 清空解析状态），极端
        #   超长输入下内容丢失/错乱。
        self._consume_oversized_buffer(tokens)

        # 降级计数每个 feed 重置（避免跨 chunk 累计掩盖后续真实降级）
        self._silent_downgrade_count.clear()
        return tokens

    def _append_tail(self, text: str) -> None:
        """把无换行增量累积到待合并分块（超长活动行的延迟拼接）。

        累计达 ``_TAIL_JOIN_STEP`` 时并入主缓冲（``_merge_tail``）——
        合并次数 ~ 尾部长度 / 步长，单次 O(缓冲长) 摊销后总成本与长度线性。
        """
        self._tail_parts.append(text)
        self._tail_len += len(text)
        if self._tail_len >= self._TAIL_JOIN_STEP:
            self._merge_tail()

    def _merge_tail(self) -> None:
        """把待合并分块并入主缓冲（``self._buffer``）。

        一次 C 级 ``join`` 完成（待合并分块 + 旧缓冲），调用方保证此后
        ``self._buffer`` 为完整未消费文本（逐行解析 / 预扫描 / 提交）。
        """
        parts = self._tail_parts
        if not parts:
            return
        if self._buffer:
            self._buffer = "".join((self._buffer, *parts))
        else:
            self._buffer = "".join(parts)
        parts.clear()
        self._tail_len = 0

    def _consume_oversized_buffer(self, tokens: list[Token]) -> None:
        """主缓冲超 ``_MAX_BUFFER_SIZE`` 时按当前状态作为一行完整消化。

        逐行循环只消费含 ``\\n`` 的完整行，残留的是模型正在输出的未换行
        尾部；单行超限时把它当一行完整处理（内容不丢，避免缓冲无界增长）。
        """
        if len(self._buffer) > self._MAX_BUFFER_SIZE:
            line = self._buffer + '\n'
            self._buffer = ''
            try:
                if self._state != _State.NORMAL:
                    self._feed_block_line(line, tokens)
                else:
                    self._parse_normal_line(line, tokens)
            except Exception:
                _logger.debug("超长尾部消化异常，降级为段落", exc_info=True)
                self._state = _State.NORMAL
                try:
                    self._handle_paragraph_line(line, tokens)
                except Exception:
                    _logger.debug("超长尾部降级段落失败", exc_info=True)
            if tokens:
                self._prev_emitted_type = tokens[-1].type

    def flush(self) -> list[Token]:
        """刷出所有剩余内容。"""
        tokens: list[Token] = []
        # ★ 先并入延迟拼接的待合并分块（见 ``_TAIL_LAG_MIN``）——提交路径必须
        #   基于完整文本（内容不丢）。
        self._merge_tail()
        _flush_bq = (self._bq_depth_stack[-1]
                     if (self._bq_active and self._bq_depth_stack) else 0)

        # ── 第1步：处理残留缓冲区 ──
        remaining = self._buffer.strip()
        if remaining:
            line = self._buffer + '\n'
            self._buffer = ''
            if self._state != _State.NORMAL:
                self._feed_block_line(line, tokens)
            else:
                self._parse_normal_line(line, tokens)

        # ── 第1.1步：列表项内块级内容收集缓冲 ──
        if self._list_block_active:
            self._flush_list_block(tokens)
        # ── Pandoc line block 收集缓冲 ──
        self._flush_line_block(tokens)

        # ── Pandoc multiline table 收集缓冲 ──
        if self._multiline_top is not None:
            if self._multiline_sep is not None:
                self._emit_multiline_table(tokens)
            else:
                self._flush_multiline_fallback(tokens)

        # ── 第1.2步：未决的 Front Matter 起始定界符（该行单独出现且文档结束）──
        if self._pending_fm is not None:
            delim = self._pending_fm
            self._pending_fm = None
            self._doc_started = True
            self._parse_normal_line(delim + '\n', tokens)

        # ── 第1.3步：未补全的 ``[id]:``（URL 待定）按段落输出 ──
        if self._pending_ref_def_text:
            self._pending_lines.append(self._pending_ref_def_text)
            self._pending_ref_def_text = ""
            self._pending_ref_def = None

        # ── 第2步：刷出非 NORMAL 状态的块 ──
        if self._state != _State.NORMAL:
            if self._state == _State.CODE_FENCE:
                if self._block_lines:
                    for l in self._block_lines:
                        tokens.append(Token(TokenType.CODE_LINE, l))
                tokens.append(Token(TokenType.CODE_FENCE_CLOSE, "",
                                    {"lang": self._block_lang}))
            elif self._state == _State.MERMAID_BLOCK:
                source = ''.join(self._block_lines).strip()
                if source:
                    # ★ 修复（Mermaid 内容丢失）：同 ``_emit_mermaid_block``，
                    #   需写入 meta["source"] 供渲染引擎取用。
                    tokens.append(Token(TokenType.MERMAID_BLOCK_CLOSE, source,
                                        {"source": source}))
            elif self._state == _State.INDENTED_CODE:
                tokens.append(Token(TokenType.CODE_FENCE_CLOSE, "", {
                    "lang": "text", "indented": True,
                }))
            elif self._state == _State.FENCED_DIV:
                self._emit_fenced_div_close(tokens)
            elif self._state == _State.FRONT_MATTER:
                self._flush_front_matter(tokens)
            elif self._state == _State.ADMONITION_BLOCK:
                self._emit_admonition_block_close(tokens)
            else:
                self._flush_block(tokens)
            self._state = _State.NORMAL

        # ── 第2.5步：标记引用块内的块级 token（flush 阶段不经过 feed 主循环）──
        if _flush_bq:
            self._mark_bq_depth(tokens, 0, _flush_bq)

        # ── 第3步：关闭引用块（先于段落刷出，确保引用内容以 BLOCKQUOTE_LINE 发出） ──
        self._emit_blockquote_close(tokens)

        # ── 第4步：关闭 admonition（引用风格 ``> [!TYPE]``）──
        #   ★ 顺序修复：必须**先于段落刷出**——告示块结束于「首个未引用行」，
        #     该行已进入 ``_pending_lines``；修复前先刷段落再发 ADMONITION_CLOSE
        #     （第5步），紧随告示之后（无空行分隔）的正文会排到告示**之前**
        #     （内容顺序颠倒）。段落缓冲只含告示之后的内容（告示正文经
        #     ``_feed_admonition_line`` 进 ``_block_lines``），交换安全。
        if self._in_admonition:
            self._emit_admonition_close_ref(tokens)

        # ── 第4.5步：未决的前置表注（其后始终没有表格）按段落输出 ──
        # 若仍有表格候选缓冲（第7/8/9步才提交），表注交由对应发射点处理，
        # 避免表注排到表格之前。
        if (self._pending_table_caption is not None
                and not self._table_pending_rows
                and self._grid_lines is None
                and self._dashed is None):
            caption = self._pending_table_caption
            self._pending_table_caption = None
            self._pending_lines.insert(0, caption)

        # ── 第5步：刷出段落缓冲 ──
        self._flush_paragraph(tokens)

        # ── 第6步：再次刷出段落 ──
        self._flush_paragraph(tokens)

        # ── 第7步：刷出残留的流式表格缓冲 ──
        if self._table_pending_rows:
            _pending_bq = self._table_pending_bq
            _mark7 = len(tokens)
            self._emit_pending_table(tokens)
            if _pending_bq and _flush_bq:
                self._mark_bq_depth(tokens, _mark7, _flush_bq)

        # ── 第8步：刷出残留的 grid table 缓冲 ──
        if self._grid_lines is not None:
            self._emit_grid_table(tokens)

        # ── 第9步：刷出残留的 simple table 缓冲 ──
        if self._dashed is not None:
            self._emit_dashed_table(tokens)

        return tokens

    # ═══════════════════════════════════════════════════════════
    # 流式预览（未闭合块实时渲染）
    # ═══════════════════════════════════════════════════════════

    #: 预览尾部行数上限——未闭合块预览每次 write 都整块重渲染，超长块
    #: （如大代码块）限制只预览最近 N 行，避免每帧 O(n²) 重渲染。
    _PREVIEW_MAX_LINES = 200

    #: 数学块预览行数上限（LaTeX 逐行重解析成本高于纯文本行，取更小上限）。
    _PREVIEW_MATH_LINES = 60

    #: Mermaid 图预览行数上限（保留首行类型声明 + 最近行）。
    _PREVIEW_MERMAID_LINES = 120

    def _preview_tail(self, lines: list, max_lines: int | None = None) -> list:
        """取预览尾部行（超限时只保留最近行）。"""
        limit = self._PREVIEW_MAX_LINES if max_lines is None else max_lines
        if len(lines) <= limit:
            return list(lines)
        return lines[-limit:]

    def _append_pending_caption_preview(self, out: list[Token]) -> list[Token]:
        """表格预览后附加暂存的前置表注（只读，不修改解析状态）。"""
        caption = self._pending_table_caption
        if caption is not None:
            out.append(Token(TokenType.TABLE_CAPTION, caption,
                             {"preview": True}))
        return out

    def _preview_table_rows(self, rows: list[list[str]]) -> list[list[str]]:
        """表格预览行（超 ``_PREVIEW_MAX_LINES`` 时保留表头 + 最近行）。

        表格预览每次 write 都整表重渲染（列宽/框线依赖全部行），无上限时
        成本随行数线性增长、累计 O(n²)（与段落/代码块的 ``_preview_tail``
        有界化不一致）。截断后成本有界：表头（列定义）始终保留，数据行只取
        最近 ``limit-1`` 行。返回浅拷贝外层列表——行内容只读，渲染层不修改。
        """
        limit = self._PREVIEW_MAX_LINES
        if len(rows) <= limit:
            return list(rows)
        keep = max(1, limit - 1)
        return [rows[0]] + rows[-keep:]

    def _append_table_tail_preview(self, out: list[Token],
                                   tail: str) -> list[Token]:
        """表格已完整行的预览后补活动行（未换行半行）文本。

        表格数据行须整行才能解析（列数/对齐/框线宽度），活动行在换行前无法
        并入表格；修复前直接忽略 → 当前正在输出的一行完全不可见（长行尤其
        明显）。此处按普通文本行预览在表格下方（换行后并入表格）。
        """
        if not tail:
            return out
        text = tail
        depth = self.bq_depth
        if depth > 0 and _is_blockquote_line(text.strip()):
            text = self._strip_bq_levels(text, depth)
        text = text.strip()
        if not text:
            return out
        # ★ 表格分隔行的活动行（``|---`` / ``|---|---|`` / ``|:--|--:|``）：
        #   分隔行属于表格语法（换行后并入表格、确定列数与对齐），不是正文
        #   ——修复前按段落预览在表格下方显示 ``|—|—|``（行内排版把 ``--``
        #   替成破折号），换行瞬间又消失。
        if self._is_table_separator_tail(text):
            return out
        out.append(Token(TokenType.PARAGRAPH, text, {"preview": True}))
        return out

    @staticmethod
    def _is_table_separator_tail(text: str) -> bool:
        """活动行是否为（未输完的）表格分隔行：只含 ``|`` / ``-`` / ``:`` /
        空白，且至少一个 ``-``。

        覆盖完整分隔行（``|---|---|``）与输入过程中的前缀形态（``|-`` /
        ``|:--`` / ``|---|``）——这类行换行后会被 ``_is_table_separator``
        识别并建立表格，预览期间不应作为正文显示。不含 ``-`` 的行（单独的
        ``|``）不匹配（仍是普通文本 / 表格行的开头）。
        """
        if not text or text[0] not in '|-:':
            return False
        saw_dash = False
        for ch in text:
            if ch == '-':
                saw_dash = True
            elif ch not in '|: \t':
                return False
        return saw_dash

    @staticmethod
    def _preview_pending_single_row(row: str) -> list[Token]:
        """流式表格缓冲的单行**预览** Token。

        仅表头行到达（分隔行未到）时，前导 pipe 且 ≥2 列的 ``| a | b |`` 按
        **表格形态**预览——避免「字面 pipe → 表格框线」的形态跳变（Markdown
        中此类单行绝大多数是表格的一部分）。提交路径对**单行**保持段落语义
        （``_emit_pending_table`` 只对 ≥2 行的强结构候选容错建表，见
        ``parse_borderless_table``）——单行无法判定是表格，属流式「信息不足」
        的固有取舍；后续数据行到达后即转为表格预览并与提交一致。

        注意：若该单行最终未成为表格（如表格结束后的列数超出残留行），预览会
        从表格形态回退为段落——这是流式「信息不足」的固有取舍，仅在罕见路径
        发生。
        """
        if row.lstrip().startswith('|'):
            cells = _parse_table_row(row)
            if len(cells) >= 2:
                return [Token(TokenType.TABLE, "", {
                    "rows": [cells],
                    "alignments": ['left'] * len(cells),
                    "preview": True,
                })]
        return [Token(TokenType.PARAGRAPH, row, {"preview": True})]

    def _peek_incomplete_tail(self) -> str:
        """返回尚未解析的尾部不完整行文本（无换行残留；无内容时为空串）。

        ``feed`` 逐行消费缓冲区：只有含 ``\\n`` 的完整行会被解析，模型正在
        输出的当前行（尚未换行）残留在 ``self._buffer``。流式预览必须把它
        一并渲染——否则逐字输出在换行到来前完全不可见（整行突发上屏）。

        仅去除尾部空白（保留行首缩进，使列表/缩进代码的预览与提交后一致）。

        ★ 超长活动行的「延迟拼接」（见 ``_TAIL_LAG_MIN``）：超长未换行尾部
        的最近 ``_TAIL_JOIN_STEP`` 个字符可能尚未并入缓冲（下次 ``feed``
        或 ``flush`` 时合并）——预览最多滞后该步长，提交路径必先合并
        （内容不丢）；把每帧 O(缓冲长) 的字符串拼接降为每步长一次。
        """
        if not self._buffer:
            return ""
        # ★ 超长活动行性能：无尾部空白时直接返回原对象（``str.rstrip`` 在
        #   结果与原串不同时会**复制整串**——超长未换行尾部每帧复制一次会
        #   累计 O(n²)）；仅尾部确有空白时才剥离。
        if not self._buffer[-1].isspace():
            return self._buffer
        return self._buffer.rstrip()

    #: 容器未闭合预览的正文行归一化模式（与 ``feed`` 的正文行处理一一对应）
    _CONTAINER_INDENT4 = "indent4"     # fenced 告示：剥离固定 4 空格 / 制表符
    _CONTAINER_QUOTE = "quote"         # 引用风格告示：剥离 ``>`` 前缀
    _CONTAINER_DETAILS = "details"     # <details>：剥离左空白（结束符 </details>）
    _CONTAINER_DIV = "div"             # fenced div：剥离左空白（结束符 :::）

    def _normalized_container_body(self, mode: str) -> tuple[list[str], str]:
        """容器块未闭合预览的正文行（含未换行活动行）+ 容器外的残留行。

        未换行活动行必须与 ``feed`` 对完整行的处理**同一归一化**——修复前
        原样并入预览，导致：

          - fenced 告示正文行保留 4 空格缩进 → 子解析按「缩进代码块」处理，
            预览冒出 ``` 围栏（提交后消失的跳变）；
          - 引用风格告示正文行保留 ``>`` → 预览渲染成 ``│ body``；
          - <details> / fenced div 正文行保留缩进 → 预览多出缩进。

        Returns:
            ``(body_lines, rest)``。``rest`` 非空表示活动行不属于本容器
            （容器在其之前已结束），调用方应交给 NORMAL 预览渲染。
        """
        body = list(self._block_lines)
        tail = self._peek_incomplete_tail()
        if not tail:
            return body, ""
        if mode == self._CONTAINER_INDENT4:
            if tail[:4] == '    ':
                body.append(tail[4:])
            elif tail[0] == '\t':
                body.append(tail[1:])
            else:
                return body, tail  # 非缩进行 → 容器结束，属新内容
            return body, ""
        if mode == self._CONTAINER_QUOTE:
            if tail.lstrip().startswith('>'):
                body.append(_get_blockquote_text(tail.strip()))
            else:
                return body, tail
            return body, ""
        # <details> / fenced div：剥离左空白（与 feed 的正文行归一化一致），
        # 结束定界行归入容器外（由 NORMAL 预览渲染）。
        stripped_tail = _strip_left(tail)
        if mode == self._CONTAINER_DETAILS:
            if stripped_tail.lower().startswith('</details'):
                return body, tail
        elif mode == self._CONTAINER_DIV:
            # 纯冒号闭合栅栏（长度 ≥3，可为 ``:::`` / ``::::`` 等）
            st = stripped_tail.strip()
            if len(st) >= 3 and st == ':' * len(st):
                return body, tail
        body.append(stripped_tail)
        return body, ""

    def peek_pending(self) -> list[Token]:
        """返回当前未闭合状态的可渲染预览 Token（只读，不改解析器状态）。

        流式渲染器每次 ``write`` 后调用：把「尚未闭合」的内容（段落/代码块/
        表格/引用/折叠块/Mermaid/数学）渲染为预览行，使流式输出实时可见；
        待块真正闭合时由 ``feed``/``flush`` 产出确定 Token 替换预览。
        返回 Token 均为**自包含序列**——可脱离解析器状态单独渲染，渲染后
        渲染引擎状态复原（成对的 OPEN/CLOSE 或一次性 token）。
        """
        try:
            return self._peek_pending_inner()
        except Exception:
            _logger.debug("peek_pending 异常，跳过本帧预览", exc_info=True)
            return []

    def _peek_pending_inner(self) -> list[Token]:
        out: list[Token] = []
        st = self._state
        # 尚未换行的尾部活动行（模型正在输出的当前行）——feed 只解析完整行，
        # 不并入预览会导致「整行突发」而非逐字上屏。
        tail = self._peek_incomplete_tail()
        tail_lines = [tail] if tail else []

        # ── Pandoc multiline table（收集中预览）──
        if self._multiline_top is not None and st == _State.NORMAL:
            if self._multiline_sep is not None:
                body = list(self._multiline_body)
                if tail and not _is_multiline_border(tail):
                    body.append(tail)
                # 预览有界化：只解析最近若干行（提交路径仍完整解析），
                # 避免超长表格流式期间每帧 O(全文) 重排。
                body = self._preview_tail(body)
                parsed = parse_multiline_table(
                    self._multiline_header, self._multiline_sep, body)
                if parsed is not None:
                    rows, aligns = parsed
                    return self._append_pending_caption_preview([
                        Token(TokenType.TABLE, "", {
                            "rows": self._preview_table_rows(rows),
                            "alignments": aligns,
                            "preview": True,
                        })])
                return out
            lines = list(self._multiline_header)
            if tail and not _is_multiline_separator(tail):
                lines.append(tail)
            if lines:
                return [Token(TokenType.PARAGRAPH, "\n".join(lines),
                              {"preview": True})]
            return out

        # ── Front Matter（未闭合预览）──
        if st == _State.FRONT_MATTER:
            closing_tail = bool(tail) and _is_front_matter_close(
                tail, self._fm_delim)
            if not closing_tail:
                # ★ 未闭合的 Front Matter 在文档结束时按 ``_flush_front_matter``
                #   回退为普通 Markdown（定界行 + 已收集行重新解析）。流式预览
                #   必须与该回退语义一致——否则以 ``---`` 开头的普通 Markdown
                #   （始终无闭合定界符）全程显示「元信息 (YAML)」卡片、提交
                #   瞬间塌缩为分隔线 + 正文。此处只交「回退源文本」，由渲染层
                #   用普通 Markdown 子渲染器预览（``_render_front_matter_preview``
                #   的 fallback 分支）。
                lines = [self._fm_delim] + list(self._fm_lines)
                if tail:
                    lines.append(tail)
                limit = self._PREVIEW_MAX_LINES
                dropped = 0
                if len(lines) > limit:
                    dropped = len(lines) - limit
                    lines = lines[-limit:]
                meta = {
                    "fallback": True,
                    "source": "\n".join(lines),
                    "preview": True,
                }
                if dropped:
                    meta["preview_dropped"] = dropped
                out.append(Token(TokenType.FRONT_MATTER, "", meta))
                return out
            # ★ 预览行数上限：Front Matter 流式期间每帧都会重建预览内容
            #   （``_front_matter_content`` 全文 join + 渲染层 YAML 解析），
            #   无上限时单帧成本 O(全文)、累计 O(n²)（20k 字符元信息块实测
            #   7.4s）。超限只保留头部（键值结构前部信息量高）并给出省略
            #   提示；提交路径不受影响（``_emit_front_matter`` 仍完整）。
            limit = self._PREVIEW_MAX_LINES
            fm = self._fm_lines
            total = len(fm)
            dropped = 0
            if total > limit:
                dropped = total - limit
                fm_lines = list(fm[:limit])
            else:
                fm_lines = list(fm)
            saved = self._fm_lines
            self._fm_lines = fm_lines
            content = self._front_matter_content()
            self._fm_lines = saved
            meta = {
                "format": _front_matter_format(self._fm_delim),
                "preview": True,
            }
            if dropped:
                meta["preview_dropped"] = dropped
            out.append(Token(TokenType.FRONT_MATTER, content, meta))
            return out

        # ── 代码类块（fenced / 缩进 / Mermaid / 数学）──
        # 代码块预览行不做截断：渲染层按行增量高亮缓存（只渲染新增行），
        # 显示侧再取尾部若干行并给出省略提示——避免每帧重渲染整段。
        if st == _State.CODE_FENCE:
            out.append(self._make_code_preview_token(
                self._block_lang, self._block_attrs, self._block_title, tail))
            return out
        if st == _State.INDENTED_CODE:
            out.append(self._make_code_preview_token("text", "", "", tail))
            return out
        if st == _State.MERMAID_BLOCK:
            # 预览与提交（``_emit_mermaid_block`` 的 ``''.join(...).strip()``）
            # 一致：去除块内行尾换行/首尾空行，避免多出 ``│ `` 空边框行。
            # 超长图保留首行（图表类型声明，决定分派） + 最近行，超出部分
            # 计入 ``preview_dropped``（渲染层给出省略提示）。
            all_lines = self._block_lines + self._preview_block_tail_lines(st, tail)
            body = all_lines
            dropped = 0
            if len(all_lines) > self._PREVIEW_MERMAID_LINES:
                keep = max(1, self._PREVIEW_MERMAID_LINES - 1)
                body = [all_lines[0]] + all_lines[-keep:]
                dropped = len(all_lines) - len(body)
            src = "".join(body).strip()
            meta = {"source": src, "preview": True}
            if dropped:
                meta["preview_dropped"] = dropped
            out.append(Token(TokenType.MERMAID_BLOCK_CLOSE, src, meta))
            return out
        if st in (_State.MATH_BLOCK, _State.DISPLAY_MATH_BLOCK):
            all_lines = self._block_lines + self._preview_block_tail_lines(st, tail)
            body = self._preview_tail(all_lines, self._PREVIEW_MATH_LINES)
            src = "\n".join(body)
            meta = {"source": src, "preview": True}
            dropped = len(all_lines) - len(body)
            if dropped:
                meta["preview_dropped"] = dropped
            out.append(Token(TokenType.MATH_BLOCK_CLOSE, src, meta))
            return out
        if st == _State.DETAILS_BLOCK:
            body_all, rest = self._normalized_container_body(
                self._CONTAINER_DETAILS)
            while body_all and not body_all[-1].strip():
                body_all.pop()
            body = self._preview_tail(body_all)
            meta = {
                "summary": self._details_summary,
                "body_lines": body,
                "preview": True,
                "open": self._details_open,
            }
            dropped = len(body_all) - len(body)
            if dropped:
                meta["preview_dropped"] = dropped
            out.append(Token(TokenType.DETAILS_CLOSE, "", meta))
            if rest:
                # 活动行是结束定界符（``</details`` / ``</details>``）时不
                # 预览（换行后容器结束）；同行其后的文本回灌 NORMAL 预览。
                _before, _after = _html_close_split(rest, 'details')
                if _after.strip():
                    out.extend(
                        self._preview_tokens_for_normal([], _after.strip()))
            return out
        if st == _State.FENCED_DIV:
            body_all, rest = self._normalized_container_body(
                self._CONTAINER_DIV)
            while body_all and not body_all[-1].strip():
                body_all.pop()
            body = self._preview_tail(body_all)
            meta = {
                "type": self._block_div_type,
                "head_text": self._block_div_head_text,
                "body_lines": body,
                "preview": True,
            }
            dropped = len(body_all) - len(body)
            if dropped:
                meta["preview_dropped"] = dropped
            out.append(Token(TokenType.FENCED_DIV_CLOSE, "", meta))
            if rest:
                # 纯冒号闭合栅栏（``:::`` / ``::::``）不在预览中出现
                # （换行后容器闭合，预览整块消失）。
                _st = _strip_left(rest).strip()
                if not (len(_st) >= 3 and _st == ':' * len(_st)):
                    out.extend(self._preview_tokens_for_normal([], rest))
            return out
        # HTML_BLOCK：已闭合行即时 emit（引擎直接逐行渲染）；未换行的尾部
        # 活动行同样即时预览，保证实时可见。
        # ★ 预览与提交同语义（修复 HTML 块预览跳变）：
        #   - <pre>：收集行 + 活动行 → 代码块预览（修复前仅活动行、且按
        #     普通 HTML 行渲染，块内完整行在闭合前完全不可见）；
        #   - <p>/<h1-6>/<blockquote>：对应块级 Token（修复前按 HTML 内容行
        #     缩进显示，提交瞬间变段落/标题/引用）；
        #   - <table>/<ul>/<ol>/<dl>：结构化 Token 预览；
        #   - 其他：内容行带开标签 attrs（居中/隐藏语义生效），闭合标签
        #     活动行不显示（同行其后文本回灌 NORMAL）。
        if st == _State.HTML_BLOCK:
            return self._html_block_preview(st, tail, out)

        # ── 表格活动状态 ──
        # 表格行必须整行才可解析（列数/对齐/宽度依赖完整行），未换行尾部
        # 不并入预览——避免半行数据被当成完整单元格渲染出错误框线。
        if st == _State.TABLE_ACTIVE:
            if self._table_rows and self._table_alignments:
                out.append(Token(TokenType.TABLE, "", {
                    "rows": self._preview_table_rows(self._table_rows),
                    "alignments": list(self._table_alignments),
                    "preview": True,
                }))
            self._append_table_tail_preview(out, tail)
            return self._append_pending_caption_preview(out)

        # ── 脚注定义续行（活动行）预览抑制 ──
        # 脚注定义内容在块闭合时才进入文末脚注列表；流式期间缩进活动行若
        # 进入常规预览会被当作缩进代码块（显示 `` ``` `` + 内容，闭合后突然
        # 变成脚注条目）。此处直接不预览（定义行本身同样不在预览中显示）。
        if (self._pending_fn_def is not None
                and self._pending_fn_def != '__def__' and tail
                and (tail.startswith('    ') or tail.startswith('\t')
                     or tail.startswith('  '))):
            return out

        # ── NORMAL 状态 ──
        # Pandoc line block 预览（收集中的 ``| 行`` + 未换行活动行）
        if self._line_block_rows:
            body = list(self._line_block_rows)
            tail_s = (tail or "").strip()
            if tail_s.startswith('| '):
                t = tail_s[2:]
                if '|' not in t.replace('\\|', ''):
                    body.append(t)
                out.append(Token(TokenType.PARAGRAPH, "\n".join(body),
                                 {"preview": True}))
                return out
            if tail_s == '|':
                out.append(Token(TokenType.PARAGRAPH, "\n".join(body + [""]),
                                 {"preview": True}))
                return out
            out.append(Token(TokenType.PARAGRAPH, "\n".join(body),
                             {"preview": True}))
            # 行块已结束：继续预览其后的新内容（不 return）

        # 待定 Front Matter 起始定界符（单独一行、下一行未到）：按分隔线预览。
        # 未换行的活动行（下一行内容）一并作为后续内容预览——修复前只预览
        # 分隔线，正在输入的下一行内容完全不可见（整行「突发」上屏）。
        if (self._pending_fm is not None and not self._pending_lines
                and not self._table_pending_rows):
            out.append(Token(TokenType.HR, "", {"preview": True}))
            if tail:
                out.extend(self._preview_tokens_for_normal([], tail))
            return out

        if self._bq_active:
            depth = self._bq_depth_stack[-1] if self._bq_depth_stack else 1
            # ★ 列表项内的引用活动行（``> - a`` 后的 ``>   > b`` / ``>   # H``
            #   / ``>   text``）：按子解析 + 容器前缀栈预览，与提交路径一致。
            #   修复前统一剥掉全部 ``>`` 后作为引用正文渲染——内层引用前缀
            #   ``│`` 丢失、列表内容缩进丢失、标题标记以字面 ``#`` 上屏。
            if (self._list_indents and self._last_list_content_col > 0
                    and tail and _is_blockquote_line(tail.strip())):
                raw_tail = tail.strip()
                j = 1
                if j < len(raw_tail) and raw_tail[j] == ' ':
                    j += 1
                inner_tail = raw_tail[j:]
                if (self._leading_indent_cols(inner_tail)
                        >= self._last_list_content_col):
                    list_depth = max(1, len(self._list_indents))
                    try:
                        mw = max(1, int(self._last_list_marker_width or 2))
                    except (TypeError, ValueError):
                        mw = 2
                    stack = [("bq", depth), ("list", list_depth, mw)]
                    sub = self._parse_sub_blocks([inner_tail.lstrip()])
                    preview_rows: list[Token] = []
                    for tok in sub:
                        tok.meta["preview"] = True
                        inner_stack = tok.meta.get("prefix_stack")
                        inner_stack = (list(inner_stack)
                                       if isinstance(inner_stack, (list, tuple))
                                       else [])
                        tok.meta["prefix_stack"] = stack + inner_stack
                        preview_rows.append(tok)
                    if preview_rows:
                        out.extend(preview_rows)
                        return out
            body = list(self._pending_lines)
            rest = ""
            tail_depth = depth
            inner_text = ""
            if tail and _is_blockquote_line(tail.strip()):
                # 未换行的引用活动行：剥离 > 前缀后按**真实嵌套深度 + 块级
                # 语法**预览（修复前只剥前缀并统一用当前深度当正文渲染：
                # `> - a` 显示字面 ``- a``、`> # H` 显示 ``# H``、`> > b`
                # 丢嵌套前缀 ``│ │``——提交瞬间全部跳变）。
                td, text = _split_blockquote(tail.strip())
                tail_depth = max(1, td)
                inner_text = text
            elif tail:
                # 不以 > 开头 → 引用块已结束，tail 属于其后的新内容
                rest = tail
            out.append(Token(TokenType.BLOCKQUOTE_OPEN, "",
                             {"depth": depth, "preview": True}))
            if body:
                tail_body = self._preview_tail(body)
                meta = {"depth": depth, "preview": True}
                dropped = len(body) - len(tail_body)
                if dropped:
                    meta["preview_dropped"] = dropped
                out.append(Token(TokenType.BLOCKQUOTE_LINE,
                                 "\n".join(tail_body), meta))
            if inner_text:
                classified = self._classify_preview_block(
                    _strip_left(inner_text).rstrip(), inner_text)
                if classified is not None:
                    if classified:
                        self._mark_bq_depth(classified, 0, tail_depth)
                        out.extend(classified)
                else:
                    out.append(Token(TokenType.BLOCKQUOTE_LINE, inner_text,
                                     {"depth": tail_depth, "preview": True}))
            out.append(Token(TokenType.BLOCKQUOTE_CLOSE, "",
                             {"depth": depth, "preview": True}))
            if rest:
                out.extend(self._preview_tokens_for_normal([], rest))
            return out

        if self._in_admonition:
            all_lines, rest = self._normalized_container_body(
                self._CONTAINER_QUOTE)
            body = self._preview_tail(all_lines)
            meta = {
                "type": self._admonition_type,
                "head_text": self._adm_head_text,
                "collapsible": self._adm_collapsible,
                "collapsed": self._adm_collapsed,
                "body_lines": body,
                "preview": True,
            }
            dropped = len(all_lines) - len(body)
            if dropped:
                meta["preview_dropped"] = dropped
            out.append(Token(TokenType.ADMONITION_CLOSE, "", meta))
            if rest:
                out.extend(self._preview_tokens_for_normal([], rest))
            return out

        if st == _State.ADMONITION_BLOCK:
            # fenced 风格：head_text 恒空（标题仅在 ``!!! type Title`` 同行文本
            # 经 meta["title"] 表达）——与提交路径 ``_emit_admonition_block_close``
            # 语义一致，不再把正文首行当头部。
            all_lines, rest = self._normalized_container_body(
                self._CONTAINER_INDENT4)
            # 去尾部空行：块未闭合时尾部空行不进入预览（提交路径同样丢弃），
            # 中间空行保留（多段正文分隔）。
            while all_lines and not all_lines[-1].strip():
                all_lines.pop()
            body = self._preview_tail(all_lines)
            meta = {
                "type": self._admonition_type,
                "title": self._adm_title,
                "collapsible": self._adm_collapsible,
                "head_text": "",
                "body_lines": body,
                "preview": True,
                "fenced": True,
            }
            dropped = len(all_lines) - len(body)
            if dropped:
                meta["preview_dropped"] = dropped
            out.append(Token(TokenType.ADMONITION_CLOSE, "", meta))
            if rest:
                out.extend(self._preview_tokens_for_normal([], rest))
            return out

        # ── 流式表格行缓冲（未遇到分隔行）：同样按「整行才可解析」处理，
        # 未换行尾部不并入（半行会改变列数推断）。
        # ★ 与提交路径（``_emit_pending_table``）**同一真源**判定：结构完整
        #   才预览为表格，否则预览为段落——修复前 ≥2 行即无条件按表格预览，
        #   而提交时严格降级为文本，导致「流式表格 → 提交瞬间变文本」跳变。
        if self._table_pending_rows:
            rows_src = self._table_pending_rows
            if len(rows_src) >= 2:
                parsed = parse_borderless_table(rows_src)
                if parsed is None:
                    # 降级预览：与提交路径一致地把候选行并入段落缓冲（顺序不变）
                    out.extend(self._preview_tokens_for_normal(
                        list(self._pending_lines) + list(rows_src), tail))
                else:
                    rows, aligns = parsed
                    out.append(Token(TokenType.TABLE, "", {
                        "rows": self._preview_table_rows(rows),
                        "alignments": aligns, "preview": True,
                    }))
                    self._append_table_tail_preview(out, tail)
            else:
                out.extend(self._preview_pending_single_row(rows_src[0]))
                self._append_table_tail_preview(out, tail)
            return self._append_pending_caption_preview(out)

        # ── Grid table（Pandoc ``+---+``）收集中的预览 ──
        if self._grid_lines is not None:
            lines = list(self._grid_lines)
            tail_consumed = False
            if tail and (_is_grid_table_border(tail)
                         or _is_grid_table_row(tail)):
                lines.append(tail)
                tail_consumed = True
            parsed = parse_grid_table(lines)
            if parsed is not None:
                rows, aligns = parsed
                meta = {
                    "rows": self._preview_table_rows(rows),
                    "alignments": aligns, "preview": True,
                }
                if self._grid_bq_depth > 0:
                    meta["bq_depth"] = self._grid_bq_depth
                out.append(Token(TokenType.TABLE, "", meta))
            else:
                out.append(Token(TokenType.PARAGRAPH, "\n".join(lines),
                                 {"preview": True}))
            if not tail_consumed:
                self._append_table_tail_preview(out, tail)
            return self._append_pending_caption_preview(out)

        # ── Pandoc simple table 收集中的预览 ──
        if self._dashed is not None:
            header, sep, rows = self._dashed
            rows2 = list(rows)
            if tail and not _is_dashed_separator(tail):
                rows2.append(tail)
            parsed = parse_dashed_table(header, sep, rows2)
            if parsed is not None:
                data, aligns = parsed
                out.append(Token(TokenType.TABLE, "", {
                    "rows": self._preview_table_rows(data),
                    "alignments": aligns, "preview": True,
                }))
            else:
                out.append(Token(TokenType.PARAGRAPH,
                                 "\n".join(list(header) + [sep] + rows2),
                                 {"preview": True}))
            return self._append_pending_caption_preview(out)

        # 暂存的前置表注（其后表格尚未开始）：按表注行预览，避免整行不可见。
        if self._pending_table_caption is not None and not (
                self._table_pending_rows or self._grid_lines is not None
                or self._dashed is not None
                or self._multiline_top is not None):
            out.append(Token(TokenType.TABLE_CAPTION,
                             self._pending_table_caption,
                             {"preview": True}))
            if self._pending_lines or tail_lines:
                out.extend(self._preview_tokens_for_normal(
                    self._pending_lines, tail))
            return out

        if self._pending_lines or tail_lines:
            out.extend(self._preview_tokens_for_normal(
                self._pending_lines, tail))
            return out

        return out

    # ═══════════════════════════════════════════════════════════
    # 流式预览：未换行活动行的语法分类（只读，不改解析器状态）
    # ═══════════════════════════════════════════════════════════

    def _html_block_preview(self, st, tail: str, out: list[Token]) -> list[Token]:
        """HTML 块活动行 / 收集行的流式预览（与提交路径同一语义）。"""
        tag = self._block_html_tag
        attrs = self._html_block_attrs or {}
        if tag == 'pre':
            # <pre>：收集行 + 活动行按代码块预览（闭合时提交同源）
            lines = list(self._html_lines)
            if tail:
                lines.append(tail)
            kept: list[str] = []
            for raw_line in lines:
                low_line = raw_line.lower()
                cleaned = _strip_inline_code_tags(raw_line)
                if (not cleaned.strip()
                        and ("<code" in low_line or "</code>" in low_line)):
                    continue
                kept.append(cleaned)
            content = "\n".join(kept).strip('\n')
            content = decode_html_entities(content)
            if content.strip():
                lang = (getattr(self, "_html_pre_lang", "")
                        or _html_pre_language(content))
                out.append(Token(TokenType.CODE_BLOCK, content, {
                    "lang": lang or "text", "attrs": "", "title": "",
                    "preview": True, "closed": False,
                    "lines": content.split("\n"),
                }))
            return out
        if tag in self._HTML_COLLECT_TAGS:
            lines = list(self._html_lines)
            # 活动行若为闭合标签（`</table>` 等）不纳入；否则作为半行不参与
            # 结构化解析（表格/列表行必须完整才能解析）。
            out.extend(self._html_collect_preview_tokens(tag, lines))
            if tail and not _strip_left(tail).lower().startswith('</' + tag):
                out.append(Token(TokenType.HTML_BLOCK_LINE, tail, {
                    "preview": True, "tag": tag, "attrs": attrs,
                }))
            return out
        if tag == 'p':
            before, after = _html_close_split(tail or '', 'p')
            if before.strip():
                out.append(Token(TokenType.PARAGRAPH, before.strip(),
                                 {"preview": True}))
            if after.strip():
                out.extend(self._preview_tokens_for_normal([], after.strip()))
            return out
        level = _HTML_HEADING_LEVELS.get(tag)
        if level is not None:
            before, after = _html_close_split(tail or '', tag)
            if before.strip():
                out.append(Token(TokenType.HEADING, before.strip(), {
                    "level": level, "preview": True,
                }))
            if after.strip():
                out.extend(self._preview_tokens_for_normal([], after.strip()))
            return out
        if tag == 'blockquote':
            before, after = _html_close_split(tail or '', 'blockquote')
            if before.strip():
                out.append(Token(TokenType.BLOCKQUOTE_LINE, before.strip(),
                                 {"depth": 1, "preview": True}))
            if after.strip():
                out.extend(self._preview_tokens_for_normal([], after.strip()))
            return out
        if not tail:
            return out
        before, after = _html_close_split(tail, tag)
        if before.strip():
            out.append(Token(TokenType.HTML_BLOCK_LINE, before, {
                "preview": True, "tag": tag, "attrs": attrs,
            }))
        if after.strip():
            out.extend(self._preview_tokens_for_normal([], after.strip()))
        return out

    def _html_collect_preview_tokens(self, tag: str,
                                     lines: list[str]) -> list[Token]:
        """结构化 HTML 块（table/ul/ol/dl）收集行的预览 Token（只读）。

        与 ``_emit_html_table`` / ``_emit_html_list`` / ``_emit_html_dl``
        同解析逻辑，但不修改解析器状态；解析不出时返回空列表（调用方按
        内容行预览兜底）。
        """
        out: list[Token] = []
        try:
            if tag == 'table':
                rows: list[list[str]] = []
                row_attr_list: list[list] = []
                row_aligns: list[list[str]] = []
                caption: str | None = None
                for raw in lines:
                    cap = _extract_html_tag_text(raw, 'caption')
                    if cap is not None:
                        caption = cap
                    for tr in _iter_html_tag_blocks(raw, 'tr'):
                        cells_attrs = list(_iter_html_cells(tr))
                        if cells_attrs:
                            rows.append([text for text, _ in cells_attrs])
                            row_attr_list.append(
                                [a for _, a in cells_attrs])
                            row_aligns.append(
                                _extract_html_cell_aligns(tr))
                if not rows:
                    return out
                norm, ncols = _layout_html_table_rows(rows, row_attr_list)
                if not norm or ncols == 0:
                    return out
                alignments = ['left'] * ncols
                for aligns in row_aligns:
                    for i, align in enumerate(aligns[:ncols]):
                        if align and alignments[i] == 'left':
                            alignments[i] = align
                out.append(Token(TokenType.TABLE, "", {
                    "rows": norm, "alignments": alignments, "preview": True,
                }))
                if caption:
                    out.append(Token(TokenType.TABLE_CAPTION, caption,
                                     {"preview": True}))
                return out
            if tag in ('ul', 'ol'):
                start = None
                if tag == 'ol':
                    raw_start = (self._html_block_attrs or {}).get("start")
                    if raw_start:
                        try:
                            start = int(str(raw_start).strip())
                        except ValueError:
                            start = None
                items = _parse_html_list_items("\n".join(lines), tag,
                                               start=start)
                for depth, ordered, number, text in items:
                    if not text:
                        continue
                    out.append(Token(TokenType.LIST_ITEM, text, {
                        "indent": (depth - 1) * 2,
                        "depth": depth,
                        "bullet": not ordered,
                        "number": number,
                        "preview": True,
                    }))
                return out
            if tag == 'dl':
                items = _parse_html_dl_items("\n".join(lines))
                current_term = ""
                for kind, text in items:
                    if kind == 'dt':
                        if current_term:
                            out.append(Token(
                                TokenType.DEFINITION_ITEM, "",
                                {"term": current_term, "preview": True}))
                        current_term = text
                        continue
                    if not text:
                        continue
                    out.append(Token(TokenType.DEFINITION_ITEM, text, {
                        "term": current_term, "preview": True,
                    }))
                    current_term = ""
                if current_term:
                    out.append(Token(TokenType.DEFINITION_ITEM, "",
                                     {"term": current_term, "preview": True}))
                return out
        except Exception:
            return []
        return out

    def _preview_tokens_for_normal(self, lines: list[str], tail: str) -> list[Token]:
        """NORMAL 状态未提交内容（段落缓冲行 + 未换行活动行）→ 预览 Token。

        ``lines``（已累积的段落行）以 PARAGRAPH 预览；``tail``（模型正在输出
        的活动行）先尝试块级语法分类——命中则以对应 Token 预览，避免
        「以纯文本预览、提交后格式突变」（``- x``→``• x``、``# x``→标题、
        ``> x``→``│ x``、``---``→分隔线）的视觉跳变。
        """
        out: list[Token] = []
        stripped_tail = _strip_left(tail).rstrip() if tail else ""
        # Setext 下划线（=== / ---）：underline 前的**整个段落**（可跨多行）成为
        # 标题内容（CommonMark：「The setext heading underline can be preceded by
        # multiple lines of text; the whole paragraph becomes the heading.」）。
        # 修复前仅单行上文识别为标题、多行时 ``=`` 生成 PARAGRAPH + HR——与
        # 提交路径现已统一的「多行 → 标题」语义对齐，消除预览/提交跳变。
        if (tail and lines and lines[0].strip()
                and self._is_preview_setext_underline(stripped_tail)):
            level = 1 if stripped_tail[0] == '=' else 2
            heading_lines = self._preview_tail(lines)
            meta = {"level": level, "preview": True}
            dropped = len(lines) - len(heading_lines)
            if dropped:
                meta["preview_dropped"] = dropped
            return [Token(TokenType.HEADING, "\n".join(heading_lines), meta)]
        if lines:
            tail_lines = self._preview_tail(lines)
            meta = {"preview": True}
            dropped = len(lines) - len(tail_lines)
            if dropped:
                meta["preview_dropped"] = dropped
            out.append(Token(TokenType.PARAGRAPH, "\n".join(tail_lines), meta))
        classified = self._classify_preview_line(tail) if tail else None
        if classified is not None:
            # ``[]`` = 该活动行换行后会被解析器消费（定义行 / 注释行）——
            # 预览同样不显示（修复前 falsy 判退化为显示字面原文）。
            out.extend(classified)
        elif tail:
            if out:
                # 保留上一预览 Token 的 meta（含 preview_dropped），仅追加活动行
                prev = out[-1]
                out[-1] = Token(TokenType.PARAGRAPH,
                                prev.content + "\n" + tail, prev.meta)
            else:
                out.append(Token(TokenType.PARAGRAPH, tail,
                                 {"preview": True}))
        return out

    @staticmethod
    def _is_preview_setext_underline(stripped: str) -> bool:
        """是否为 Setext 下划线行（仅 ``=`` 或仅 ``-``，忽略空格，≥3）。"""
        if len(stripped) < 3 or stripped[0] not in ('=', '-'):
            return False
        ch = stripped[0]
        count = 0
        for c in stripped:
            if c == ch:
                count += 1
            elif c != ' ':
                return False
        return count >= 3

    def _classify_preview_line(self, line: str) -> list[Token] | None:
        """把未换行的活动行按块级语法分类为预览 Token（无副作用）。

        仅覆盖「行首标记即可确定」的语法：列表续行 / 引用 / 分隔线 / 缩进
        代码 / 代码围栏 / 标题 / 无序列表 / 有序列表。检测复用主解析路径的
        辅助函数，保证预览与提交后的格式一致；任何不确定或异常情况返回
        ``None``（回退纯文本段落预览），且**绝不修改解析器状态**。
        """
        try:
            stripped = _strip_left(line).rstrip()
            if not stripped:
                return None

            # 缩进代码块（4 空格 / tab 开头，且不在列表/告示上下文）——与
            # ``_parse_normal_line`` 的缩进代码检测条件一致：预览为代码块，
            # 避免「纯文本预览 → 提交后变带围栏代码块」的形态跳变。
            if (line[:4] == '    ' or (line and line[0] == '\t')) \
                    and not self._in_admonition \
                    and not self._list_indents:
                content = line[4:] if line[:4] == '    ' else line[1:]
                return [Token(TokenType.CODE_BLOCK, content.rstrip('\n'), {
                    "lang": "text", "attrs": "", "title": "",
                    "preview": True, "closed": False,
                })]

            # 列表续行（上一 Token 为 LIST_ITEM 且缩进匹配）
            if (self._last_token_type is TokenType.LIST_ITEM
                    and self._last_list_indent >= 0):
                leading = 0
                for ch in line:
                    if ch in ' \t':
                        leading += 1
                    else:
                        break
                if leading >= self._last_list_content_col:
                    # ★ 列表项内的**块级起始行**（引用 / 围栏 / 子列表 / 标题）
                    #   优先按块级语义预览并带列表内容缩进前缀：修复前一律按
                    #   续行处理，``- 项\n  > 引用`` 流式期间原样显示 ``> 引用``
                    #   （提交后是 ``│ 引用``）、嵌套子列表 ``    - c`` 显示为
                    #   缩进 6 列的字面 ``- c``（提交后是缩进 4 列的 ``▪ c``）。
                    nested = self._classify_preview_nested(line)
                    if nested is not None:
                        return nested
                    return [Token(TokenType.LIST_ITEM, line.rstrip(), {
                        "continuation": True,
                        "indent": self._last_list_indent,
                        "depth": len(self._list_indents) or 1,
                        "marker_width": self._last_list_marker_width,
                        "preview": True,
                    })]

            return self._classify_preview_block(stripped, line)
        except Exception:
            return None

    def _classify_preview_block(self, stripped: str, line: str) -> list[Token] | None:
        """块级语法预览分类（引用 / 分隔线 / 围栏 / 标题 / 列表）。

        供 ``_classify_preview_line``（顶层活动行）与 ``_classify_preview_nested``
        （列表项内块级起始行）共用；只读解析器状态，未命中 / 异常返回 ``None``。
        """
        try:
            first = stripped[0]

            # TOC 标记（整行 ``[TOC]`` / ``[[TOC]]``，大小写不敏感）——与提交
            # 路径同源；修复前活动行期间按字面 ``[TOC]`` 文本显示。
            if stripped.strip().upper() in ('[TOC]', '[[TOC]]'):
                return [Token(TokenType.TOC_MARKER, "", {"preview": True})]

            # 引用（内层按块级语法递归分类并补引用前缀——修复前内层
            # ``- a`` / ``# H`` / ``---`` 只当普通文本，提交瞬间跳变）
            if first == '>':
                depth, text = _split_blockquote(stripped)
                depth = max(1, depth)
                inner_tokens = None
                if text:
                    inner_tokens = self._classify_preview_block(
                        _strip_left(text).rstrip(), text)
                if inner_tokens is not None:
                    # ``[]`` = 引用内活动行换行后被解析器消费（定义行等）→
                    # 预览不显示（修复前 falsy 判退化为显示 ``│ [a]: url``）。
                    if inner_tokens:
                        self._mark_bq_depth(inner_tokens, 0, depth)
                    return inner_tokens
                return [
                    Token(TokenType.BLOCKQUOTE_OPEN, "",
                          {"depth": depth, "preview": True}),
                    Token(TokenType.BLOCKQUOTE_LINE, text,
                          {"depth": depth, "preview": True}),
                    Token(TokenType.BLOCKQUOTE_CLOSE, "",
                          {"depth": depth, "preview": True}),
                ]

            # 分隔线（仅由同一字符与空格组成且 ≥3）。★ ``=`` 不是分隔线字符
            # （CommonMark HR 仅 ``-`` / ``*`` / ``_``）——单独出现的 ``=====``
            # 按段落预览（与提交路径一致）；上文多行 + ``=`` 下划线的分隔线
            # 语义由 ``_preview_tokens_for_normal`` 显式处理。
            if first in '-*_':
                n = 0
                ok = True
                for c in stripped:
                    if c == first:
                        n += 1
                    elif c != ' ':
                        ok = False
                        break
                if ok and n >= 3:
                    return [Token(TokenType.HR, "", {"preview": True})]

            # 代码围栏（★ 超长活动行不可能是围栏行——免每帧对其扫描）
            if (first in ('`', '~') and len(stripped) <= _FENCE_LINE_MAX_PROBE
                    and _is_code_fence_line(stripped)):
                info = self._try_code_fence_start(stripped)
                if info is not None:
                    lang = str(info.get('lang') or '')
                    # ★ 围栏语言为 mermaid（`` ```mermaid ``）时提交路径进入
                    #   MERMAID 块（``_start_code_fence``）——活动行预览同样给
                    #   空图表预览（修复前按代码围栏预览 `` ```mermaid [mermaid] ``
                    #   ，换行瞬间变成 ``📊 (空图表)``）。
                    if lang.lower().startswith('mermaid'):
                        return [Token(TokenType.MERMAID_BLOCK_CLOSE, "", {
                            "source": "", "lang": lang, "preview": True,
                        })]
                    return [Token(TokenType.CODE_BLOCK, "", {
                        "lang": info.get('lang') or 'text',
                        "attrs": info.get('attrs', ""),
                        "title": info.get('title', ""),
                        "preview": True, "closed": False,
                    })]

            # 标题（# 后必须跟空格）
            if first == '#':
                level = 0
                i = 0
                while i < len(stripped) and stripped[i] == '#':
                    level += 1
                    i += 1
                if 1 <= level <= 6 and i < len(stripped) and stripped[i] == ' ':
                    text = _rstrip_trailing_hashes(stripped[i + 1:].strip())
                    if text.endswith('}'):
                        brace = text.rfind('{')
                        if brace >= 0 and self._parse_heading_attrs(
                                text[brace + 1:-1].strip()) is not None:
                            text = text[:brace].strip()
                    return [Token(TokenType.HEADING, text,
                                  {"level": level, "preview": True})]

            # 无序列表
            ul = self._try_ul_item(stripped, line)
            if ul is not None:
                return [Token(TokenType.LIST_ITEM, ul['text'], {
                    "indent": ul['indent'],
                    "depth": self._preview_list_depth(ul['indent']),
                    "bullet": True,
                    "marker_width": 2 + (4 if ul.get('todo') else 0),
                    "todo": ul.get('todo', False),
                    "checked": ul.get('checked', False),
                    "cancelled": ul.get('cancelled', False),
                    "preview": True,
                })]

            # 有序列表（``#.`` 自动编号在预览中不推进计数）
            ol = self._try_ol_item(stripped, line, allocate=False)
            if ol is not None:
                return [Token(TokenType.LIST_ITEM, ol['text'], {
                    "indent": ol['indent'],
                    "depth": self._preview_list_depth(ol['indent']),
                    "bullet": False, "number": ol['number'],
                    "marker_width": (ol.get('marker_width',
                                            len(str(ol['number'])) + 2)
                                     + (4 if ol.get('todo') else 0)),
                    "start": ol.get('start', ol['number']),
                    "todo": ol.get('todo', False),
                    "checked": ol.get('checked', False),
                    "cancelled": ol.get('cancelled', False),
                    "delimiter": ol.get('delimiter', '.'),
                    "preview": True,
                })]

            # Pandoc example list（``(@)`` / ``(@label)``，编号列表语义）
            ex = self._try_example_item(stripped, line, allocate=False)
            if ex is not None:
                return [Token(TokenType.LIST_ITEM, ex['text'], {
                    "indent": ex['indent'],
                    "depth": self._preview_list_depth(ex['indent']),
                    "bullet": False, "number": ex['number'],
                    "marker_width": (ex.get('marker_width',
                                            len(str(ex['number'])) + 2)
                                     + (4 if ex.get('todo') else 0)),
                    "start": ex.get('start', ex['number']),
                    "todo": ex.get('todo', False),
                    "checked": ex.get('checked', False),
                    "cancelled": ex.get('cancelled', False),
                    "delimiter": ex.get('delimiter', '.'),
                    "preview": True,
                })]
        except Exception:
            return None
        # ★ 其余块级起始语法的活动行预览兜底（HTML 开标签 / details / 告示 /
        #   fenced div / 数学块 / 表格行 / 行块 / 定义行 / 注释行）——
        #   未命中时返回 ``None``（调用方回退原有段落预览）。
        return self._preview_block_start_fallback(stripped, line)

    #: 活动行「完整行」子解析兜底可处理的块级起始首字符（HTML / 告示 /
    #: fenced div / 数学 / 表格 / 行块 / 定义行 / 注释行）。
    _PREVIEW_LINE_FALLBACK_CHARS = frozenset("<!?:$\\|[")

    #: 活动行预览解析缓存条目上限（超限整体清空）。
    _PREVIEW_LINE_CACHE_MAX = 64

    #: 活动行兜底解析的帧成本节流起点（行字符数）：短于此值逐帧实时。
    _PREVIEW_LINE_THROTTLE_MIN = 64

    def _preview_block_start_fallback(self, stripped: str,
                                      line: str) -> list[Token] | None:
        """未换行活动行「块级起始语法」的预览兜底（与换行后的提交同源）。

        把活动行当作**完整一行**交给隔离子解析器（``feed`` + ``peek_pending``），
        取其 committed + 未闭合预览 Token——与「该行已收到换行」的预览一致。
        修复前 ``_classify_preview_block`` 只覆盖列表 / 引用 / 分隔线 / 围栏 /
        标题 / TOC，以下块级起始语法在活动行阶段以字面原文显示、换行瞬间变成
        语义化块（形态跳变）：HTML 开标签（``<div>`` / ``<p>`` / ``<h1>`` /
        ``<blockquote>`` / ``<pre>`` / ``<table>`` / ``<details>`` / ``<hr>`` /
        空元素…）、告示（``!!!`` / ``???``）、fenced div（``:::``）、数学块
        （``$$`` / ``$$...$$`` / ``\\[...\\]``）、表格行（``| a | b |``）、
        行块（``| line block``）、定义行（``[a]: url`` / ``[^1]: note``）与
        注释行（``[//]: ...``，换行后不显示）。

        返回语义：

          - ``None``：不是可确定的块级起始（普通文本行等）——调用方回退原有
            段落预览逻辑（软换行合并语义不变）；
          - ``[]``：该行换行后会被解析器消费（定义行 / 注释行）——活动行同样
            不显示（修复前显示字面原文、换行瞬间消失）；
          - 非空列表：对应的预览 Token（与换行后的预览同源）。

        隔离：子解析器使用**影子 RenderContext**（拷贝 ref_map / fn_map /
        fn_order / fn_blocks / abbr_map / 标题计数器等可变状态），预览解析的
        登记（参考链接 / 脚注定义）不污染主上下文；结果按行文本缓存（有界），
        返回**拷贝**（调用方会写 token.meta，如引用前缀），缓存对象不被原地修改。
        """
        if not stripped or stripped[0] not in self._PREVIEW_LINE_FALLBACK_CHARS:
            return None
        # 快速预筛：只对「首字符即可判定为块级起始」的行做子解析（普通文本行
        # 不进入，避免每帧无谓的子解析成本）。
        first = stripped[0]
        if first == '!':
            if stripped[:3] != '!!!':
                return None
        elif first == '?':
            if stripped[:3] != '???':
                return None
        elif first == ':':
            if not (stripped.startswith(':::')
                    or (len(stripped) > 1 and stripped[1] in ' \t')):
                return None
        elif first == '$':
            if len(stripped) < 2 or stripped[1] != '$':
                return None
        elif first == '|':
            if not (_is_table_row(stripped) or stripped == '|'
                    or stripped.startswith('| ')):
                return None
        elif first == '[':
            if ']:' not in stripped:
                return None
        elif first == '<':
            # HTML 块起始：details 或块级 HTML 标签（`<p>` / `<h1>` / `<div>` …）
            if not (self._try_details_open(stripped)
                    or self._try_block_html(stripped) is not None):
                return None
        cache = self._preview_line_cache
        if stripped in cache:
            cached = cache[stripped]
            if cached is None:
                return None
            return [Token(t.type, t.content, dict(t.meta or {})) for t in cached]
        # ★ 帧成本节流（超长活动行）：子解析是 O(行长) 的整行解析，逐字符
        #   写入会退化为 O(n²)（3000 字符的 ``<div>…`` / ``$$…$$`` 逐字符
        #   写入实测 0.5~0.9s）。短行（< 64 字符）逐帧实时；长行按增长步长
        #   ``clamp(上次长度 // 8, 64, 512)`` 复用上次结果（刷新次数 ~O(log n)，
        #   总成本与行长线性，滞后 ≤ 步长；提交路径不受影响）。
        throttle = self._preview_line_throttle
        if (throttle is not None
                and len(stripped) >= self._PREVIEW_LINE_THROTTLE_MIN):
            prev_key, prev_result = throttle
            prev_len = len(prev_key)
            if (len(stripped) >= prev_len
                    and self._same_line_append(prev_key, stripped)):
                step = prev_len // 8
                if step < 64:
                    step = 64
                elif step > 512:
                    step = 512
                if len(stripped) - prev_len < step:
                    if prev_result is None:
                        return None
                    return [Token(t.type, t.content, dict(t.meta or {}))
                            for t in prev_result]
        try:
            sub = RegexFreeBlockParser(ctx=self._shadow_render_ctx())
            tokens = list(sub.feed(stripped + "\n"))
            pending = sub.peek_pending()
            if pending:
                tokens.extend(pending)
            if not tokens:
                # 消费型行（参考链接 / 脚注定义 / 注释行）
                result: list[Token] | None = []
            elif all(t.type is TokenType.PARAGRAPH for t in tokens):
                # 普通文本行：``| `` 行块（``_handle_table`` 的 line block 分支）
                # 与 HTML 块段落（``<p>x`` 的子解析结果是 PARAGRAPH）本身就是
                # 块级语义，采用子解析结果；其余回退段落预览。
                result = tokens if stripped[0] in '|<' else None
            else:
                result = tokens
        except Exception:
            _logger.debug("活动行预览子解析异常，回退段落预览", exc_info=True)
            return None
        materialized: list[Token] | None = None
        if result is not None:
            materialized = []
            for t in result:
                meta = dict(t.meta or {})
                if t.type is TokenType.HTML_BLOCK_LINE:
                    # 活动行 HTML 内容行走预览渲染的**尾部窗口化**
                    # （``_window_html_line_token``）——超长单行每帧整行渲染
                    # 会随行长线性累计（10000 字符单行逐字符写入实测 1.4s）。
                    meta["preview"] = True
                materialized.append(Token(t.type, t.content, meta))
        if len(cache) >= self._PREVIEW_LINE_CACHE_MAX:
            cache.clear()
        cache[stripped] = materialized
        self._preview_line_throttle = (stripped, materialized)
        if materialized is None:
            return None
        return [Token(t.type, t.content, dict(t.meta or {})) for t in materialized]

    @staticmethod
    def _same_line_append(prev: str, curr: str) -> bool:
        """``curr`` 是否为 ``prev``（同一活动行的）纯追加（O(1) 两端窗口比对）。

        逐字符写入时每帧比较全文前缀是 O(行长)（累计 O(n²)）——只比首尾窗口
        即可判定「同一行的追加」（行被换行 / 切换后起点或旧尾部不再一致）。
        """
        n = len(prev)
        if n == 0 or len(curr) < n:
            return False
        if curr is prev:
            return True
        head = 16 if n > 16 else n
        if prev[:head] != curr[:head]:
            return False
        tail = 32 if n > 32 else n
        return prev[n - tail:] == curr[n - tail:n]

    def _shadow_render_ctx(self) -> RenderContext:
        """活动行预览子解析用的**影子** RenderContext（不污染主上下文）。"""
        src = self._ctx
        return RenderContext(
            ref_map=dict(getattr(src, "ref_map", {}) or {}),
            fn_map=dict(getattr(src, "fn_map", {}) or {}),
            fn_order=list(getattr(src, "fn_order", ()) or []),
            fn_blocks=set(getattr(src, "fn_blocks", ()) or set()),
            abbr_map=dict(getattr(src, "abbr_map", {}) or {}),
            fn_counter=int(getattr(src, "fn_counter", 0) or 0),
            heading_numbering=bool(getattr(src, "heading_numbering", False)),
            heading_counters=dict(getattr(src, "heading_counters", {}) or {}),
            toc=getattr(src, "toc", None),
        )

    def _classify_preview_nested(self, line: str) -> list[Token] | None:
        """列表项内**块级起始行**的预览 Token（带列表前缀元数据）。

        与提交路径 ``_handle_list_block_line`` → ``_flush_list_block`` 同语义：
        剥离列表内容缩进后按块级语法分类；非块级起始（普通文本续行）返回
        ``None``（调用方按列表续行处理）。非列表项 token 标记
        ``list_depth`` / ``list_marker_width``，由渲染层补内容缩进前缀。
        """
        content_col = self._last_list_content_col
        if content_col <= 0 or len(line) <= content_col:
            return None
        inner_line = line[content_col:]
        inner_stripped = _strip_left(inner_line).rstrip()
        if not inner_stripped:
            return None
        toks = self._classify_preview_block(inner_stripped, inner_line)
        if toks is None:
            return None
        if not toks:
            # ``[]`` = 内层活动行换行后会被解析器消费（定义行 / 注释行）→ 不显示
            return []
        depth = len(self._list_indents) or 1
        if toks[0].type is TokenType.LIST_ITEM:
            # 列表项内的**子列表**：层级 = 当前层 + 1（与提交路径
            # ``_update_list_indent`` 后的 depth 一致）——它自身就是列表行，
            # 不再叠加列表内容前缀。
            for tok in toks:
                tok.meta["depth"] = depth + 1
            return toks
        try:
            mw = max(1, int(self._last_list_marker_width or 2))
        except (TypeError, ValueError):
            mw = 2
        for tok in toks:
            tok.meta.setdefault("list_depth", depth)
            tok.meta.setdefault("list_marker_width", mw)
        return toks

    def _preview_list_depth(self, indent: int) -> int:
        """按 ``_update_list_indent`` 的规则（不修改状态）计算列表深度。"""
        indents = self._list_indents
        if not indents or indent > indents[-1]:
            return len(indents) + 1
        if indent < indents[-1]:
            n = len(indents)
            while n > 0 and indent < indents[n - 1]:
                n -= 1
            if n == 0 or indent != indents[n - 1]:
                return n + 1
            return n
        return len(indents)

    def _preview_code_tail_lines(self, tail: str) -> list[str]:
        """代码块预览的未换行活动行（若为本块的结束围栏则不纳入）。

        ★ 性能：结束围栏行必须极短（`` ``` `` / `~~~` + 可选语言/属性串），
        超长活动行（minified JSON / base64 / 长 URL，可达数十万字符）不可能是
        结束围栏——直接纳入（免每帧对其 ``strip()`` + 围栏扫描的 O(长度)
        开销；修复前 20 万字符单行每帧约 0.4ms，流式累计明显）。
        """
        if not tail:
            return []
        tail = self._strip_preview_tail_bq(tail)
        if not tail:
            return []
        if len(tail) > _FENCE_LINE_MAX_PROBE:
            return [tail]
        stripped = tail.strip()
        fchar, flen, _ = _get_fence_info(stripped)
        if (fchar and fchar == self._block_fence_char
                and flen >= self._block_fence_len):
            return []
        return [tail]

    def _make_code_preview_token(self, lang: str, attrs: str, title: str,
                                 tail: str) -> Token:
        """构造代码块预览 Token——携带**行列表**（``meta["lines"]``）。

        修复前以 ``"\\n".join(...)`` 传整段字符串，渲染层再 ``split("\\n")``
        还原行——每帧对（可能数千行的）内容做一次 O(全文) 的 join + split 往返。
        改为直接传行列表（尾部活动行为空时零拷贝复用内部缓冲），渲染层按行
        增量高亮，省去往返。
        """
        lines = self._preview_code_lines
        tail_lines = self._preview_code_tail_lines(tail)
        if tail_lines:
            lines = lines + tail_lines
        return Token(TokenType.CODE_BLOCK, "", {
            "lang": lang, "attrs": attrs, "title": title,
            "preview": True, "closed": False,
            "preview_dropped": self._preview_code_dropped,
            "lines": lines,
            "highlight_lines": parse_highlight_lines(attrs),
            "linenos": parse_linenos(attrs),
            "lineno_start": parse_lineno_options(attrs)[1],
            "lineno_step": parse_lineno_options(attrs)[2],
        })

    def _strip_preview_tail_bq(self, tail: str) -> str:
        """预览活动行的引用块 ``>`` 前缀剥离（引用块内时）。

        引用块内的代码 / 数学行以**剥离前缀后**的内容进入块缓冲，而**未换行
        的活动行**取自原始解析缓冲（未剥离）——不剥离会让预览内容混入 ``>``
        （如 ``> $$`` 块的预览公式变成 ``> x = 1``），与提交态不一致。
        """
        if not tail:
            return tail
        if not (self._bq_in_recursion > 0 or self._bq_active):
            return tail
        if tail.lstrip()[:1] != '>':
            return tail
        try:
            _depth, text = _split_blockquote(tail)
        except Exception:
            return tail
        return text

    def _preview_block_tail_lines(self, st, tail: str) -> list[str]:
        """Mermaid/数学块预览的未换行活动行（结束定界符不纳入内容）。

        ★ 性能：结束定界符行必然很短（``$$`` / ``\\]`` / 围栏行）——超长活动
        行直接纳入，免每帧 ``strip()`` 的 O(长度) 开销（同 ``_preview_code_tail_lines``）。
        """
        if not tail:
            return []
        tail = self._strip_preview_tail_bq(tail)
        if not tail:
            return []
        if len(tail) > _FENCE_LINE_MAX_PROBE:
            return [tail]
        stripped = tail.strip()
        if st == _State.MERMAID_BLOCK and _is_code_fence_line(stripped):
            return []
        if st == _State.MATH_BLOCK and stripped == '$$':
            return []
        if st == _State.DISPLAY_MATH_BLOCK and stripped == r'\]':
            return []
        return [tail]

    # ═══════════════════════════════════════════════════════════
    # 预扫描
    # ═══════════════════════════════════════════════════════════

    def _prescan_block_skip(self, raw_line: str) -> bool:
        """预扫描：该行是否属于代码 / 数学块（不得把其中文本当定义扫描）。

        维护与块解析一致的轻量状态机（围栏代码 / 缩进代码 / ``$$`` / ``\\[``）：
        命中块内行（含开启/闭合行本身）返回 True（跳过定义扫描），否则 False。
        空白行重置「上一行是否空行」标记；仅做保守跳过（不把正文误判为
        代码——正文里的定义仍照常收录）。
        """
        lead = 0
        n = len(raw_line)
        while lead < n and raw_line[lead] in ' \t':
            lead += 1
        s = raw_line[lead:]
        if not s.strip():
            self._prescan_prev_blank = True
            self._prescan_indented = False
            return True
        # 围栏代码块内（含闭合围栏行）
        if self._prescan_fence is not None:
            fc, fl = self._prescan_fence
            t = s.strip()
            if len(t) >= fl and t[0] == fc and all(c == fc for c in t):
                self._prescan_fence = None
                self._prescan_prev_blank = False
            return True
        # 数学块内（``$$`` / ``\[`` 定界）
        if self._prescan_math is not None:
            t = s.strip()
            if self._prescan_math == '$$':
                if t == '$$' or t.endswith('$$'):
                    self._prescan_math = None
            else:
                if t.endswith('\\]'):
                    self._prescan_math = None
            self._prescan_prev_blank = False
            return True
        # 缩进代码块内 / 缩进续行（链接定义至多 3 空格缩进；4+ 为代码或
        # 段落续行，其中的 ``[id]:`` 不是定义）
        if lead >= 4 or raw_line.startswith('\t'):
            self._prescan_indented = True
            self._prescan_prev_blank = False
            return True
        if self._prescan_indented:
            self._prescan_indented = False
        # 围栏代码块开启行（` ```` / `~~~`，≤3 空格缩进；反引号围栏 info
        # 不允许再含反引号）
        if lead <= 3 and len(s) >= 3 and s[0] in ('`', '~') and s[:3] == s[0] * 3:
            fc = s[0]
            k = 1
            while k < len(s) and s[k] == fc:
                k += 1
            rest = s[k:]
            if not (fc == '`' and '`' in rest):
                self._prescan_fence = (fc, k)
                self._prescan_prev_blank = False
                return True
        # 数学块开启行（``$$`` / ``\[``；同一行闭合时不进入块状态）
        t = s.strip()
        if lead <= 3 and t.startswith('$$'):
            if not (len(t) > 2 and t.endswith('$$')):
                self._prescan_math = '$$'
            self._prescan_prev_blank = False
            return True
        if lead <= 3 and t.startswith('\\['):
            if not (len(t) > 2 and t.endswith('\\]')):
                self._prescan_math = '\\['
            self._prescan_prev_blank = False
            return True
        self._prescan_prev_blank = False
        return False

    def _prescan_refs(self, start: int = 0):
        """预扫描参考链接 [id]: url 和脚注定义 [^id]: content。

        ``start``：本次 feed 新增文本在缓冲中的起始下标。feed 开始时缓冲
        **不含换行**（上一次 feed 已消费全部完整行），故首个换行只可能出现在
        ``start`` 之后——从 ``start`` 起找首个换行（而非从 0 起全缓冲扫描），
        避免超长未换行活动行下每帧 O(缓冲长) 的扫描累计 O(n²)。首行仍取
        **完整行**（``buf[:nl+1]``，含此前累积的部分行内容），后续行正常推进。
        """
        try:
            buf = self._buffer
            if start >= len(buf):
                return
            n = len(buf)
            pos = start
            first = True
            while pos < n:
                nl = buf.find('\n', pos)
                if nl == -1:
                    break
                line = buf[:nl + 1] if (first and start) else buf[pos:nl + 1]
                first = False
                pos = nl + 1
                # 代码/数学块内容不是链接/脚注定义（状态跨 feed 保持）
                if self._prescan_block_skip(line.rstrip('\n')):
                    continue
                stripped = _strip_left(line)
                if not stripped:
                    continue
                # 注释行（``[//]: # (comment)``）不是引用链接定义——与
                # ``_parse_normal_line`` 的注释跳过逻辑保持一致（修复前
                # 预扫描把它收录进 ``ctx.ref_map``，历史实现 close() 渲染出
                # 伪造的「引用链接」条目 ``[//] #``）。
                if stripped.startswith('[//]:'):
                    continue
                if stripped[0] == '[':
                    colon_pos = stripped.find(']:')
                    if colon_pos > 0:
                        ref_id = stripped[1:colon_pos]
                        if '^' not in ref_id and not self._is_valid_ref_label(ref_id):
                            # 非法标签（含未转义方括号 / 超长）→ 非定义（正文行）
                            continue
                        if '^' not in ref_id:
                            rest = stripped[colon_pos + 2:].strip()
                            dest = self._parse_ref_destination(rest)
                            if dest is None:
                                continue
                            url, after_url = dest
                            title = ''
                            if after_url and after_url[0] in '"\'':
                                quote = after_url[0]
                                end = after_url.find(quote, 1)
                                if end > 0:
                                    title = after_url[1:end]
                            if url and ref_id:
                                self._ctx.ref_map[normalize_ref_label(ref_id)] = (
                                    url, title)
                        else:
                            ref_id = ref_id[1:]
                            content = stripped[colon_pos + 2:].strip()
                            if ref_id and content:
                                # ★ 只登记内容，**不**在预扫描阶段预入 fn_order——
                                #   编号顺序的唯一真源是「引用出现顺序」（与流式增量
                                #   渲染一致）。预扫描会在解析前就看到文档后部的定义，
                                #   使一次性渲染 / 历史回放的编号退化为「定义顺序」，
                                #   与流式生成时（引用先出现）的编号互换（同一文档
                                #   两种渲染路径不一致）。未引用定义由
                                #   ``_render_footnotes`` 末尾按字母序补列。
                                self._ctx.fn_map[ref_id] = content
        except Exception:
            _logger.debug("_prescan_refs预扫描异常", exc_info=True)

    @staticmethod
    def _find_url_end(text: str) -> int:
        """找到 URL 的结束位置（遇到空白或结尾）。"""
        i = 0
        in_parentheses = 0
        while i < len(text):
            ch = text[i]
            if ch == '%' and i + 2 < len(text):
                i += 3
                continue
            if ch in ' \t':
                if in_parentheses == 0:
                    break
            elif ch == '(':
                in_parentheses += 1
            elif ch == ')':
                in_parentheses -= 1
                if in_parentheses < 0:
                    break
            i += 1
        return i

    @classmethod
    def _parse_ref_destination(cls, rest: str) -> tuple[str, str] | None:
        """解析参考式链接定义的目标（支持 ``<...>`` 包裹、URL 内含空格）。

        CommonMark 链接定义的目标可用 ``<...>`` 包裹，包裹内允许空格：
        ``[x]: <https://e.com/a b>``。修复前按空白切分 → URL 截断为
        ``<https://e.com/a``、剩余部分被误当标题或丢弃。

        Returns:
            ``(url, 目标之后的剩余文本)``；无目标返回 ``None``。
        """
        rest = rest.strip()
        if not rest:
            return None
        if rest.startswith('<'):
            end = rest.find('>', 1)
            if end < 0:
                return None
            url = rest[1:end].strip()
            if not url:
                return None
            return url, rest[end + 1:].strip()
        url_end = cls._find_url_end(rest)
        url = rest[:url_end].strip()
        if not url:
            return None
        return url, rest[url_end:].strip()

    # ═══════════════════════════════════════════════════════════
    # 行处理分发
    # ═══════════════════════════════════════════════════════════

    def _try_attribute_block(self, stripped: str,
                             tokens: list[Token]) -> bool:
        """识别并消费 Pandoc 独立属性块行（True = 已归属/消费）。

        规则：
          - 属性体必须是合法 Pandoc 属性（``.cls`` / ``#id`` / ``k=v``）；
            含 ``:`` 的既有花括号语法（``{color:red}``）不匹配 → 不吞内容；
          - 紧邻前一段落尚未 flush（``_pending_lines`` 非空）→ 记入待定
            属性，随 PARAGRAPH token 的 meta 携带（显示上不可见）；
          - 紧随 token 流中的上一块（无空行分隔）→ 合并进该块 meta；
          - 跨 chunk 时上一块已在之前 feed 渲染（``_prev_emitted_type``
            可归属）→ 直接消费（属性本身不可见，不产生正文）；
          - 其余（文档开头 / 空行之后）→ False，按普通段落显示原文。
        """
        from ._pandoc_attrs import parse_pandoc_attrs
        attrs = parse_pandoc_attrs(stripped[1:-1])
        if attrs is None:
            return False
        if self._pending_lines:
            self._pending_para_attrs = attrs
            return True
        target = None
        if tokens:
            last = tokens[-1]
            if last.type is not TokenType.EMPTY_LINE:
                target = last
        elif self._prev_emitted_type not in (None, TokenType.EMPTY_LINE):
            # 跨 chunk：上一块已在之前 feed 渲染（类型可能是代码块关闭围栏 /
            # 表格表注等派生 token）——属性块本身不可见，直接消费。
            return True
        if target is None:
            return False
        meta = dict(target.meta or {})
        prev = meta.get('attrs')
        if isinstance(prev, dict):
            merged = dict(prev)
            classes = list(merged.get('classes') or [])
            for cls in attrs.get('classes') or []:
                if cls not in classes:
                    classes.append(cls)
            if classes:
                merged['classes'] = classes
            if attrs.get('id'):
                merged['id'] = attrs['id']
            kv = dict(merged.get('attrs') or {})
            kv.update(attrs.get('attrs') or {})
            if kv:
                merged['attrs'] = kv
            meta['attrs'] = merged
        else:
            meta['attrs'] = attrs
        target.meta = meta
        return True

    def _parse_normal_line(self, line: str, tokens: list[Token]):
        """NORMAL 状态：按首字符调度表分派语法检测。"""
        stripped = _strip_left(line).rstrip('\n')

        # ── Pandoc 独立属性块行（``{.cls #id key=val}``）──
        # 属性属于**前一个块**（Pandoc attribute block），显示上不可见：
        # 能归属时附加到最近块的 meta 并消费该行；无法归属时按普通段落处理
        # （不吞正文）。``{color:red}`` 等既有花括号语法（含 ``:``）不匹配。
        if (len(stripped) >= 3 and stripped.startswith('{')
                and stripped.endswith('}')
                and self._try_attribute_block(stripped, tokens)):
            return

        # ── Pandoc multiline table（顶/底长横线 + 列段分隔）──
        # 顶边框先进入候选收集；遇到列段分隔行后收集正文，底边框时提交。
        # 未形成表格（无分隔行 / 被其它块打断）时回退为「分隔线 + 段落」，
        # 内容不丢。
        if self._multiline_top is not None:
            # 引用块内的 multiline table：后续行仍带 ``>`` 前缀，交给引用递归
            # 剥离后再进入本方法（否则 ``> H1`` 会原样进入表头）。
            if (self._bq_active and self._bq_in_recursion == 0
                    and _is_blockquote_line(stripped)):
                self._parse_blockquote(stripped, tokens)
                return
            if (self._bq_active and self._bq_in_recursion == 0
                    and not _is_blockquote_line(stripped)):
                # 引用结束：先提交表格，当前行继续按顶层内容解析（关闭引用）
                if self._multiline_sep is not None:
                    self._emit_multiline_table(tokens)
                else:
                    self._flush_multiline_fallback(tokens)
            if self._handle_multiline_line(line, stripped, tokens):
                return
        elif (not self._pending_lines and not self._table_pending_rows
                and not self._list_indents and self._grid_lines is None
                and self._dashed is None
                and _is_multiline_border(stripped)):
            self._start_multiline_table(stripped, tokens)
            return

        # ── Pandoc line block 结束（非 ``|`` 行出现）──
        if self._line_block_rows and not stripped.startswith('|'):
            self._flush_line_block(tokens)

        # ── 列表上下文延续判定（空行后延迟决策，见 ``_maybe_end_list_context``）──
        # 必须在任何块级分派之前：顶层新块（标题/段落/围栏/引用…）出现即
        # 结束列表；缩进行 / 列表项 / 懒续行保留（嵌套列表跨空行后层级正确）。
        self._maybe_end_list_context(line, stripped)

        # ── 收集中的 Pandoc grid / simple table 续行 ──
        # 收集期间的行只做「并入 / 结束」判定（缩进语义不参与，数据行可含
        # 前导空格）；起始判定在列表项内的块级容器收集之后（见下）。
        # ★ 引用行（``>`` 前缀）不在此判定：外层行带前缀会误判「不是表格
        #   续行」而提前提交；引用内的表格由 ``_parse_blockquote`` 剥离前缀
        #   后递归进入本方法处理。
        _bq_line = _is_blockquote_line(stripped)
        if self._dashed is not None and not _bq_line:
            if stripped and not _is_dashed_separator(stripped):
                # 收集**原始行**（保留前导空格）——simple table 的列位置由字符
                # 偏移决定，去左空白会破坏列切分
                self._dashed[2].append(line.rstrip('\n'))
                return
            self._emit_dashed_table(tokens)
        if self._grid_lines is not None and not _bq_line:
            if _is_grid_table_border(stripped) or _is_grid_table_row(stripped):
                self._grid_lines.append(stripped)
                return
            self._emit_grid_table(tokens)

        # ── Front Matter（文档头元信息块）──
        # 仅文档最开头（尚无任何内容行）且非引用块递归内识别；首行定界符
        # 先暂存，下一行非空才确认（空行时回退为分隔线/段落，避免把文档
        # 开头的 ``---`` 分隔线误判为 Front Matter）。
        if (not self._doc_started and self._bq_in_recursion == 0):
            if self._try_front_matter_line(line, stripped, tokens):
                return

        # Empty
        if not stripped or _is_empty_line(stripped):
            self._handle_empty_line(tokens)
            return

        # ── Pandoc 前置表注推进（``Table: 说明`` 位于表格上方）──
        # 暂存行在下一非空行到来时判定：可能开始表格 → 继续保留（表格发射
        # 时随 TABLE 追加）；否则按普通段落输出（Pandoc 语义：非表格上下文
        # 下它就是正文），保持在更早段落行之前。
        if self._pending_table_caption is not None:
            if not self._line_may_start_table(stripped):
                # 普通文本行可能是 simple table 的表头/段落续行：暂存保持，
                # 由 ``_flush_paragraph``（段落结束）或表格发射点接管；遇到
                # 明确的新块起始则先按段落输出表注（顺序不丢）。
                if self._starts_new_block(stripped):
                    caption = self._pending_table_caption
                    self._pending_table_caption = None
                    self._pending_lines.insert(0, caption)

        # ── 块引用懒续行（CommonMark lazy continuation）──
        # 引用块内未完成段落的续行可省略 ``>`` 前缀：``> foo\nbar`` 中 ``bar``
        # 仍属引用内容（渲染 ``│ foo`` / ``│ bar``）。修复前该行触发引用块关闭，
        # ``bar`` 以无前缀的顶层段落上屏，引用被腰斩。
        # 仅当引用块内已有未完成段落、且本行不是新块起始（列表/标题/围栏/
        # HTML 块…）时视为续行——否则按既有逻辑关闭引用块（保守，避免把真正
        # 的新块吞进引用）。
        if (self._bq_active and self._bq_in_recursion == 0
                and self._pending_lines
                and not _is_blockquote_line(stripped)
                and not self._starts_new_block(stripped)):
            self._handle_paragraph_line(line, tokens)
            return

        # ── 注释行：[//]: # (comment) 或 [//]: # comment ──
        if stripped.startswith('[//]:'):
            return

        # ── Pandoc 前置表注识别（表格**上方**的 ``Table: 说明``）──
        # 仅接受明确前缀（``: 说明`` 与定义列表冲突，仍只支持后置形式），且
        # 要求当前无未完成段落/表格候选——避免把正文行误判为表注。
        if (self._pending_table_caption is None
                and not self._pending_lines
                and not self._table_pending_rows
                and self._bq_in_recursion == 0
                and not (self._prev_emitted_type is TokenType.TABLE
                         or (tokens and tokens[-1].type is TokenType.TABLE))
                and self._is_prefixed_table_caption(stripped)):
            self._pending_table_caption = self._try_table_caption(stripped)
            if self._pending_table_caption is not None:
                return

        # ── 参考式链接定义的多行标题（前一行为 ``[id]: url``，本行为缩进
        #    标题）——补全 ref_map 并消费本行（不作为正文输出）。 ──
        if self._pending_ref_title is not None:
            ref_id = self._pending_ref_title
            self._pending_ref_title = None
            title = self._try_ref_title_line(line)
            if title is not None:
                pair = self._ctx.ref_map.get(ref_id)
                if pair is not None:
                    self._ctx.ref_map[ref_id] = (pair[0], title)
                return

        # ── 参考式链接定义的「URL 在下一行」（前一行为 ``[id]:``，本行为
        #    缩进 URL，可带同行标题）——补全 ref_map 并消费本行。 ──
        if self._pending_ref_def is not None:
            ref_id = self._pending_ref_def
            pending_text = self._pending_ref_def_text
            self._pending_ref_def = None
            self._pending_ref_def_text = ""
            parsed = self._try_ref_def_url_line(line)
            if parsed is not None:
                url, title = parsed
                self._ctx.ref_map[ref_id] = (url, title)
                return
            # 下一行不是 URL → 暂存的原定义行按段落输出（不静默丢弃），
            # 本行继续常规处理。
            if pending_text:
                self._pending_lines.append(pending_text)

        # ── 列表项内的块级容器（缩进 ≥ 列表内容列 → 收集/子解析）──
        if self._handle_list_block_line(line, stripped, tokens):
            return

        # ── Pandoc simple / grid table 起始（列表项外；列表项内的缩进块已由
        #    上方 ``_handle_list_block_line`` 收集后子解析，保留缩进语义）──
        if _is_dashed_separator(stripped) and self._pending_lines:
            if len(self._pending_raw_lines) == len(self._pending_lines):
                header = list(self._pending_raw_lines)
            else:
                header = list(self._pending_lines)
            self._pending_lines = []
            self._pending_raw_lines = []
            self._pending_para_attrs = None
            self._dashed = (header, stripped, [])
            return
        if _is_grid_table_border(stripped):
            self._flush_paragraph(tokens)
            self._emit_blockquote_close(tokens)
            if self._table_pending_rows:
                self._emit_pending_table(tokens)
            self._grid_lines = [stripped]
            self._grid_bq_depth = (self._bq_depth_stack[-1]
                                   if self._bq_depth_stack else 0)
            return

        first = stripped[0] if stripped else ''

        # ── 脚注定义续行（缩进 4 空格 / Tab；可跨空行分段）──
        # 必须在字母快速通道与缩进代码检测之前——否则缩进续段会被当作
        # 缩进代码块（``[^1]: 首段`` 后的 ``    次段`` 渲染成代码块）或被
        # 段落通道吞掉。空行保留待定状态（GFM 脚注支持多段落），遇到非
        # 缩进行即清除。
        if self._pending_fn_def is not None and self._pending_fn_def != '__def__':
            if self._is_fn_continuation_line(line):
                if self._append_fn_continuation(
                        self._pending_fn_def, line, self._pending_fn_blank):
                    self._pending_fn_blank = False
                    return
                self._pending_fn_def = None
                self._pending_fn_blank = False
            else:
                self._pending_fn_def = None
                self._pending_fn_blank = False

        # ── 定义续行检查（必须在字母快速通道之前，防止续行被段落吞噬） ──
        if self._pending_fn_def == '__def__':
            if line.startswith('    ') or line.startswith('\t'):
                # ★ 保留定义内容列之后的相对缩进：定义续段可含缩进代码块
                #   （8 空格 = 4 定义缩进 + 4 代码缩进）。修复前 ``strip()``
                #   把相对缩进一并丢弃 → 代码块退化为普通文本。
                raw = _rstrip_line(line)
                cont = raw[4:] if raw[:4] == '    ' else raw[1:]
                if cont.strip():
                    self._def_cont_buffer.append(cont)
                    return
            elif stripped.startswith(':'):
                pass
            else:
                self._pending_fn_def = None

        # ── 缩进代码块（CommonMark：4 空格 / Tab 缩进）──
        # 必须在字母快速通道之前检查——否则以字母/数字开头的缩进行会被
        # 段落通道吞掉，缩进代码块语法完全失效。按 CommonMark 语义：不中断
        # 进行中的段落、不在列表/告示上下文内、不抢占脚注/定义续行。
        if ((line[:4] == '    ' or (line and line[0] == '\t'))
                and not self._in_admonition
                and not self._pending_lines
                and not self._table_pending_rows
                and self._pending_fn_def is None
                and not self._list_indents):
            self._flush_paragraph(tokens)
            self._emit_blockquote_close(tokens)
            self._start_indented_code(line, tokens)
            return

        # ── GFM 无前导 pipe 表格行检测（在字母快速通道前拦截） ──
        # 如 "Name|Age" 或 "a|b|c" 样式的行，避免被段落吞噬
        # ★ 排除 blockquote 行（> 前缀）和递归引用块内部
        # ★ 排除列表项：- item | detail 之类不应误判为表格
        # ★ 排除定义列表标记行（``: | a | b |`` / ``~ | a | b |``）：定义正文
        #   本身可以是表格，冒号/波浪号不是表格内容（修复前冒号进入表头单元格，
        #   定义列表被整块吞成表格）。
        first_non_space = stripped.lstrip()
        list_prefix = False
        if first_non_space:
            ch0 = first_non_space[0]
            if ch0 in ('-', '*', '+') and len(first_non_space) > 1 and first_non_space[1] == ' ':
                list_prefix = True
            elif ch0.isdigit() and '. ' in first_non_space[:4]:
                list_prefix = True
            elif (ch0 in (':', '~') and len(first_non_space) > 1
                  and first_non_space[1] in ' \t'):
                list_prefix = True
        if (self._bq_in_recursion == 0
                and not self._table_pending_rows
                and not list_prefix
                and '|' in stripped
                and not stripped.startswith('|')
                and not _is_blockquote_line(stripped)):
            check = stripped.replace('\\|', '')
            parts = [p.strip() for p in check.split('|') if p.strip()]
            # 至少 2 个非空部分（单 pipe 分隔）且非分隔行
            if len(parts) >= 2 and not _is_table_separator(stripped):
                self._table_pending_rows.append(stripped)
                return

        # ── 表格表注（字母开头的 ``Table: 说明`` 必须在此拦截）──
        # 字母快速通道会把 ``Table: ...`` 直接当段落，且不会关闭活动表格；
        # 此处在快速通道前识别表注，先收尾表格再发射说明行。
        if (self._state == _State.TABLE_ACTIVE
                or self._prev_emitted_type is TokenType.TABLE
                or (tokens and tokens[-1].type is TokenType.TABLE)):
            caption_text = self._try_table_caption(stripped)
            if caption_text is not None:
                if self._state == _State.TABLE_ACTIVE:
                    self._emit_table(tokens)
                tokens.append(Token(TokenType.TABLE_CAPTION, caption_text))
                return

        # ── 字母快速通道 ──
        if self._may_be_paragraph_text(first, stripped):
            if self._bq_active and self._bq_in_recursion == 0:
                self._emit_blockquote_close(tokens)
            if self._table_pending_rows:
                self._emit_pending_table(tokens)

            # ── 列表续行检测：上一 Token 是 LIST_ITEM 且当前行缩进匹配 →
            #   产出续行 Token（渲染为对齐列表内容的缩进行）。
            #   ★ 修复（跨 chunk 状态丢失）：不再要求「本次 feed 的 tokens
            #   末项为 LIST_ITEM」——跨 feed 时 tokens 为空，原条件失效导致
            #   续行降级为普通段落；改用实例级 ``_last_token_type``（跨 feed
            #   保留），且不再把续行拼进上一 Token（拼入的多行内容含 \n，
            #   渲染为字面换行破坏单行模型），统一产出独立续行 Token。
            if self._try_list_continuation(line, tokens):
                return

            self._handle_paragraph_line(line, tokens)
            return

        # 关闭引用块
        if self._bq_active and self._bq_in_recursion == 0:
            if first != '>' or not _is_blockquote_line(stripped):
                self._emit_blockquote_close(tokens)

        # ── 非首字符可检测的逻辑 ──
        # （定义续行已移至快速通道前）

        # 脚注续行
        if self._pending_fn_def is not None and self._pending_fn_def != '__def__':
            if line.startswith('    ') or line.startswith('\t') or line.startswith('  '):
                if self._append_fn_continuation(
                        self._pending_fn_def, line, self._pending_fn_blank):
                    self._pending_fn_blank = False
                    return
                self._pending_fn_def = None
                self._pending_fn_blank = False
            else:
                self._pending_fn_def = None
                self._pending_fn_blank = False

        # 表格活动状态（与 ``_feed_block_line`` 同规则：已建立表格后用宽松
        # 数据行判定，兼容无前导 pipe 的数据行）
        if self._state == _State.TABLE_ACTIVE:
            header_cols = len(self._table_rows[0]) if self._table_rows else None
            if _is_table_data_row(stripped, header_cols):
                self._table_rows.append(_normalize_table_cells(
                    _parse_table_row(stripped), header_cols))
                return
            self._emit_table(tokens)

        # 流式表格行缓冲
        if self._table_pending_rows:
            if _is_blockquote_line(stripped):
                if not self._table_pending_bq:
                    # 缓冲来自引用块外、当前行是引用行 → 先刷出缓冲
                    self._emit_pending_table(tokens)
                # 引用内表格（_table_pending_bq）：交由引用递归剥离前缀后
                # 继续判断（本分支不处理，避免 ````> | a | b |```` 被当作行）
            elif _is_table_separator(stripped):
                self._start_table(stripped, tokens)
                return
            elif _is_table_row(stripped):
                if len(self._table_pending_rows) >= 100:
                    self._emit_pending_table(tokens)
                self._table_pending_rows.append(stripped)
                return
            else:
                self._emit_pending_table(tokens)

        # Admonition 续行（或新的 [!TYPE] 切换）
        if self._in_admonition and first == '>':
            # 剥离告示标记行自身的引用层数（``> > [!NOTE]`` 的正文仍是
            # ``> > body``，剥 2 层后为 ``body``）；更深层的 ``>`` 是正文内
            # 的嵌套引用，保留给正文子解析。
            text = self._strip_bq_levels(
                stripped, max(1, int(getattr(self, "_adm_depth", 1) or 1)))
            # 检测是否切换为新的 [!TYPE] 告示（支持 Obsidian 折叠标记 ``+``/``-``）
            marker = _parse_admonition_marker(text)
            if marker is not None:
                new_type, adm_text, collapsible, collapsed = marker
                # 关闭当前告示，打开新的
                self._emit_admonition_close_ref(tokens)
                self._admonition_type = new_type
                self._adm_head_text = adm_text
                self._adm_collapsible = collapsible
                self._adm_collapsed = collapsed
                self._block_lines = []  # 正文行（head 另存）
                tokens.append(Token(TokenType.ADMONITION_OPEN, adm_text, {
                    "type": new_type, "depth": 1,
                    "collapsible": collapsible, "collapsed": collapsed,
                }))
                return
            self._block_lines.append(text)  # 供流式预览
            tokens.append(Token(TokenType.ADMONITION_LINE, text,
                                {"depth": 1, "type": self._admonition_type}))
            return

        # ── 表格表注（表格下方紧跟的说明行）──
        # ★ 同时检查「本行刚发射的 TABLE」：数据行结束 / 表注行触发
        #   ``_emit_table`` 时 ``_prev_emitted_type`` 要到本函数返回后才更新，
        #   修复前紧跟表格的 ``Table: 说明`` / ``: 说明`` 无法识别（前者降级
        #   为普通段落、后者被当成定义列表项）。
        if (self._prev_emitted_type is TokenType.TABLE
                or (tokens and tokens[-1].type is TokenType.TABLE)):
            caption_text = self._try_table_caption(stripped)
            if caption_text is not None:
                tokens.append(Token(TokenType.TABLE_CAPTION, caption_text))
                return

        # ═══════════════════════════════════════════════════════════
        # 首字符调度表
        # ═══════════════════════════════════════════════════════════
        if self._dispatch_normal_line(first, stripped, line, tokens):
            return

        # 段落（fallback）
        if self._try_list_continuation(line, tokens, require_prev_list_item=True):
            return
        self._handle_paragraph_line(line, tokens)

    # ── Front Matter（文档头元信息块） ───────────────────

    def _try_front_matter_line(self, line: str, stripped: str,
                               tokens: list[Token]) -> bool:
        """文档开头 Front Matter 起始/确认逻辑（返回 True 表示行已处理）。

        - 已暂存待定定界符：本行非空 → 确认 Front Matter 并收集；本行空 →
          回退：定界符按普通 Markdown（分隔线）解析，空行照常发射。
        - 本行是定界符且尚未开始文档 → 暂存待定，不产出（等下一行确认）。
        """
        if self._pending_fm is not None:
            delim = self._pending_fm
            self._pending_fm = None
            if not stripped:
                self._doc_started = True
                self._parse_normal_line(delim + '\n', tokens)
                self._handle_empty_line(tokens)
                return True
            self._start_front_matter(delim)
            self._feed_front_matter_line(line, stripped, tokens)
            return True
        fm_delim = _front_matter_delim(stripped)
        if fm_delim is not None:
            self._pending_fm = fm_delim
            return True
        if stripped:
            self._doc_started = True
        return False

    def _start_front_matter(self, delim: str) -> None:
        self._state = _State.FRONT_MATTER
        self._fm_delim = delim
        self._fm_lines = []

    def _feed_front_matter_line(self, line: str, stripped: str,
                                tokens: list[Token]) -> None:
        if _is_front_matter_close(stripped, self._fm_delim):
            self._emit_front_matter(tokens)
        else:
            self._fm_lines.append(line.rstrip('\n'))

    def _emit_front_matter(self, tokens: list[Token]) -> None:
        content = self._front_matter_content()
        if self._fm_delim == '{' and not _is_json_object(content):
            # ★ 非法 JSON：``{`` 开头的普通多行文本（未加围栏的 JSON 片段 /
            #   正文）不是 JSON Front Matter——回退为普通 Markdown 行，既不
            #   误显示为「元信息」卡片，也不丢内容。合法 JSON 仍按元信息渲染
            #   （既有行为不变）。
            self._state = _State.NORMAL
            self._doc_started = True
            lines = ['{'] + list(self._fm_lines) + ['}']
            self._fm_lines = []
            self._fm_delim = ''
            for ln in lines:
                self._parse_normal_line(ln + '\n', tokens)
            return
        tokens.append(Token(TokenType.FRONT_MATTER, content,
                            {"format": _front_matter_format(self._fm_delim)}))
        self._state = _State.NORMAL
        self._doc_started = True
        self._fm_lines = []
        self._fm_delim = ''

    def _front_matter_content(self) -> str:
        """Front Matter 内容文本（JSON 补回 ``{``/``}`` 定界符以构成合法 JSON）。"""
        body = '\n'.join(self._fm_lines)
        if self._fm_delim == '{':
            return '{\n' + body + '\n}' if body else '{}'
        return body

    def _flush_front_matter(self, tokens: list[Token]) -> None:
        """未闭合的 Front Matter → 回退为普通 Markdown 重新解析（不丢内容）。

        ★ 完整状态机重解析：用独立子解析器（置 ``_doc_started=True`` 跳过文档头
        Front Matter 识别）feed + flush 整段回退文本——修复前逐行只调
        ``_parse_normal_line``，无法处理跨行块状态（代码围栏/表格/引用/列表），
        回退内容的行序/块形态错乱（如未闭合代码块行被拆到围栏后）。子解析器与流
        式预览回退（``_render_markdown_fallback``）走完全相同的普通 Markdown
        解析，保证「预览 == 提交」。
        """
        delim = self._fm_delim or '---'
        lines = [delim] + list(self._fm_lines)
        self._state = _State.NORMAL
        self._doc_started = True
        self._fm_lines = []
        self._fm_delim = ''
        try:
            sub = RegexFreeBlockParser(ctx=self._ctx)
            sub._doc_started = True
            tokens.extend(sub.feed("\n".join(lines) + "\n"))
            tokens.extend(sub.flush())
        except Exception:
            _logger.debug("Front Matter 回退解析异常，降级逐行段落", exc_info=True)
            for ln in lines:
                if ln.strip():
                    tokens.append(Token(TokenType.PARAGRAPH, ln, {}))

    # ── 子块递归解析（details / fenced div 正文） ────────

    _MAX_SUB_PARSE_DEPTH = 8

    def _parse_sub_blocks(self, lines: list[str]) -> list[Token]:
        """把块内原始行递归解析为子 Token（块级语法完整支持）。

        供 ``<details>`` 等容器块的正文使用：正文行以普通 Markdown 语义
        （列表 / 代码块 / 引用 / 强调 …）解析，而非仅逐行行内渲染。
        共享同一 ``RenderContext``（脚注 / 参考式链接 / 缩写跨块生效）。
        """
        if not lines or self._sub_parse_depth >= self._MAX_SUB_PARSE_DEPTH:
            return []
        text = "\n".join(lines)
        if not text.strip():
            return []
        sub = RegexFreeBlockParser(ctx=self._ctx)
        sub._sub_parse_depth = self._sub_parse_depth + 1
        out = sub.feed(text + "\n")
        out.extend(sub.flush())
        return out

    # ── 表格表注 ────────────────────────────────────────

    @staticmethod
    def _is_prefixed_table_caption(stripped: str) -> bool:
        """是否带有**明确**表格表注前缀（前缀后须为空白或行尾）。

        用于前置表注（表格上方）识别：``Table: 说明`` / ``Table caption:`` /
        ``Caption:`` / ``表注:`` / ``表:``。要求前缀后是空白，避免
        ``table:foo`` 这类正文被吞。
        """
        lower = stripped.lower()
        for prefix in ('table caption:', 'table:', 'caption:', '表注:', '表:'):
            if lower.startswith(prefix):
                rest = stripped[len(prefix):]
                return not rest or rest[0] in ' \t'
        return False

    @staticmethod
    def _try_table_caption(stripped: str) -> str | None:
        """识别表格表注行（``: 说明`` / ``Table: 说明`` / ``表: 说明``）。"""
        if not stripped:
            return None
        if stripped[0] == ':' and len(stripped) > 1 and stripped[1] in ' \t':
            text = stripped[1:].strip()
            return text or None
        lower = stripped.lower()
        for prefix in ('table caption:', 'table:', 'caption:', '表注:', '表:'):
            if lower.startswith(prefix):
                text = stripped[len(prefix):].strip()
                return text or None
        return None

    def _dispatch_normal_line(self, first: str, stripped: str, line: str,
                               tokens: list[Token]) -> bool:
        """按首字符查表分派语法检测。返回 True 表示行已处理，False 降级为段落。"""

        def _handle_heading() -> bool:
            try:
                heading = self._try_heading(stripped)
                if heading is not None:
                    self._flush_paragraph(tokens)
                    self._emit_blockquote_close(tokens)
                    stack = self._list_item_prefix_stack(line)
                    if stack is None:
                        self._list_indents.clear()
                    else:
                        # 列表项内的标题：保留列表上下文并补内容缩进前缀
                        heading.meta["prefix_stack"] = stack
                    tokens.append(heading)
                    return True
            except Exception:
                count = self._silent_downgrade_count.get('heading', 0) + 1
                self._silent_downgrade_count['heading'] = count
                _logger.warning("Heading解析异常，降级为段落", exc_info=True)
                if count > 5:
                    raise
            return False

        def _handle_fence() -> bool:
            try:
                fence = self._try_code_fence_start(stripped)
                if fence is not None:
                    self._flush_paragraph(tokens)
                    self._emit_blockquote_close(tokens)
                    self._start_code_fence(fence, tokens)
                    if fence.get('extra'):
                        if self._state == _State.MERMAID_BLOCK:
                            tokens.append(Token(TokenType.MERMAID_LINE, fence['extra']))
                        else:
                            tokens.append(Token(TokenType.CODE_LINE, fence['extra']))
                    return True
            except Exception:
                count = self._silent_downgrade_count.get('fence', 0) + 1
                self._silent_downgrade_count['fence'] = count
                _logger.warning("Code fence解析异常，降级为段落", exc_info=True)
                if count > 5:
                    raise
            if stripped.startswith('~ '):
                # Pandoc 定义列表的波浪号标记（``Term`` / ``~ def``）：非代码
                # 围栏的 ``~`` 行交给定义列表处理（无前导术语时降级为段落）。
                return _handle_definition()
            return False

        def _handle_hash() -> bool:
            """``#`` 开头：ATX 标题优先，其次 Pandoc 自动编号列表（``#.`` / ``#)``）。"""
            if _handle_heading():
                return True
            if len(stripped) >= 3 and stripped[0] == '#' and stripped[1] in '.)' \
                    and stripped[2] in ' \t':
                return _handle_ordered_list()
            return False

        def _handle_html() -> bool:
            lower_check = stripped.lower().lstrip()
            if lower_check.startswith('</details') or lower_check.startswith('</summary'):
                return False
            if self._is_stray_html_close(stripped):
                # 孤立闭合标签（无对应开块）：静默消费——修复前被当作 HTML 块
                # 起始，后续内容全部吞进伪块。
                return True
            if self._try_details_open(stripped):
                self._flush_paragraph(tokens)
                self._emit_blockquote_close(tokens)
                self._start_details(stripped, tokens)
                return True
            tag = self._try_block_html(stripped)
            if tag is not None:
                self._flush_paragraph(tokens)
                self._emit_blockquote_close(tokens)
                if tag == 'hr':
                    # HTML 水平分隔线 → 分隔线 Token（修复前渲染为 ``▸ <hr>``
                    # 标签行 + 空行，与 Markdown ``---`` 呈现不一致）。
                    tokens.append(Token(TokenType.HR))
                    # ★ 同行标签后的剩余文本（``<hr> 后文``）回灌，不再丢弃。
                    tail = _after_open_tag_text(stripped)
                    if tail:
                        self._emit_html_rest(tail, tokens)
                    return True
                self._start_html_block(tag, tokens, stripped)
                return True
            return False

        def _handle_bracket() -> bool:
            if ']:' in stripped:
                try:
                    fn = self._try_fn_def(stripped)
                    if fn is not None:
                        self._flush_paragraph(tokens)
                        self._handle_fn_def(fn, tokens)
                        return True
                    if self._try_ref_link(stripped):
                        return True
                except Exception:
                    count = self._silent_downgrade_count.get('bracket', 0) + 1
                    self._silent_downgrade_count['bracket'] = count
                    _logger.warning("脚注/参考链接解析异常，降级为段落", exc_info=True)
                    if count > 5:
                        raise
            # ★ TOC 标记变体：大小写不敏感 + ``[[TOC]]`` 双括号（MediaWiki /
            #   markdown-it-toc 常见写法）。修复前仅精确匹配大写 ``[TOC]``，
            #   ``[toc]`` 原样输出、``[[TOC]]`` 被当 wikilink 显示为 ``TOC``。
            if stripped.strip().upper() in ('[TOC]', '[[TOC]]'):
                self._flush_paragraph(tokens)
                self._emit_blockquote_close(tokens)
                tokens.append(Token(TokenType.TOC_MARKER, ""))
                return True
            return False

        def _handle_fenced_div() -> bool:
            if len(stripped) >= 3 and stripped[:3] == ':::':
                try:
                    self._flush_paragraph(tokens)
                    self._emit_blockquote_close(tokens)
                    self._handle_fenced_div_open(stripped, tokens)
                    return True
                except Exception:
                    count = self._silent_downgrade_count.get('fenced_div', 0) + 1
                    self._silent_downgrade_count['fenced_div'] = count
                    _logger.warning("Fenced div解析异常，降级为段落", exc_info=True)
                    if count > 5:
                        raise
            return False

        def _handle_definition() -> bool:
            try:
                def_item = self._try_definition(stripped)
                if def_item is not None:
                    # ★ Pandoc 定义列表：``:`` 之前的**整个段落**是术语，可跨
                    #   多行 / 多个术语（``Term1\nTerm2\n: def`` 两个术语共享
                    #   同一组定义）。修复前只取最后一行作 term、其余行被
                    #   flush 成独立段落（第一个术语丢失定义关系）。
                    terms = [
                        ln.strip() for ln in self._pending_lines
                        if isinstance(ln, str) and ln.strip()
                    ]
                    self._pending_lines = []
                    self._pending_raw_lines = []
                    self._pending_para_attrs = None
                    term = terms[-1] if terms else ""
                    # ★ 将续行内容合并到前一个 DEFINITION_ITEM 中（不是当前这个）
                    if self._def_cont_buffer:
                        cont_text = '\n'.join(self._def_cont_buffer)
                        if tokens and tokens[-1].type is TokenType.DEFINITION_ITEM:
                            old_content = tokens[-1].content
                            tokens[-1] = Token(TokenType.DEFINITION_ITEM,
                                               old_content + '\n' + cont_text,
                                               tokens[-1].meta)
                        else:
                            # 跨 feed 无前一个 DEFINITION_ITEM，暂存到 pending_lines
                            self._pending_lines.append(cont_text)
                        self._def_cont_buffer.clear()
                    self._flush_paragraph(tokens)
                    self._emit_blockquote_close(tokens)
                    # ★ Pandoc 定义列表的正文是**块级内容**：``: - a`` /
                    #   ``: ``` `` / ``: | a | b |`` 应按列表 / 代码块 / 表格
                    #   渲染（修复前定义行内容按行内文本处理，后续缩进行还会
                    #   被误判为新的列表/表格：``: | a | b |`` 被当作表格候选，
                    #   冒号进入表头单元格；``: ``` `` 则泄漏围栏、重复闭合）。
                    #   复用列表项内块级容器收集机制：标记行渲染 ``Term:``，
                    #   正文按内容列缩进子解析（流式预览同样可见）。
                    indent = self._leading_indent_cols(stripped)
                    if self._definition_starts_block(def_item):
                        marker_terms = list(terms) if terms else (
                            [term] if term.strip() else [])
                        if self._maybe_start_list_block_item(
                                def_item, indent, indent + 2,
                                marker={
                                    "definition": True,
                                    "term": term,
                                    "terms": marker_terms,
                                    "indent": indent,
                                },
                                tokens=tokens, force=True):
                            # 渲染前缀宽度按 ``Term: `` 的显示列宽（术语可含
                            # CJK / 行内 Markdown）；源文内容列是 ``: `` 之后
                            # 的 2 列——两者用途不同，收集时用前者、子解析
                            # 渲染缩进用后者。
                            self._last_list_marker_width = (
                                self._definition_marker_width(term))
                            self._pending_fn_def = '__def__'
                            return True
                    meta = {"term": term, "indent": 0}
                    if terms:
                        meta["terms"] = terms
                    tokens.append(Token(TokenType.DEFINITION_ITEM, def_item,
                                        meta))
                    self._pending_fn_def = '__def__'
                    return True
            except Exception:
                count = self._silent_downgrade_count.get('definition', 0) + 1
                self._silent_downgrade_count['definition'] = count
                _logger.warning("定义列表解析异常，降级为段落", exc_info=True)
                if count > 5:
                    raise
            return False

        def _handle_colon() -> bool:
            """处理 : 开头的行：先试 fenced div (:::)，再试定义列表 (: text)。"""
            if _handle_fenced_div():
                return True
            return _handle_definition()

        def _handle_setext_or_hr() -> bool:
            try:
                if self._try_setext_or_hr(stripped, first, tokens, line):
                    return True
            except Exception:
                count = self._silent_downgrade_count.get('setext_or_hr', 0) + 1
                self._silent_downgrade_count['setext_or_hr'] = count
                _logger.warning("Setext/HR解析异常，降级为段落", exc_info=True)
                if count > 5:
                    raise
            if first in ('-', '*'):
                try:
                    ul = self._try_ul_item(stripped, line)
                    if ul is not None:
                        self._flush_paragraph(tokens)
                        self._emit_blockquote_close(tokens)
                        if self._maybe_start_list_block_item(
                                ul['text'], ul['indent'], ul['indent'] + 2,
                                marker={"bullet": True}, tokens=tokens):
                            return True
                        self._update_list_indent(ul['indent'])
                        # 标记显示宽度：符号 + 空格；任务项再加复选框 ``[x] ``（4）
                        _mw = 2 + (4 if ul.get('todo') else 0)
                        tokens.append(Token(TokenType.LIST_ITEM, ul['text'], {
                            "indent": ul['indent'], "depth": len(self._list_indents),
                            "bullet": True, "marker_width": _mw,
                            "todo": ul.get('todo', False),
                            "checked": ul.get('checked', False),
                            "cancelled": ul.get('cancelled', False),
                        }))
                        self._last_token_type = TokenType.LIST_ITEM
                        self._last_list_indent = ul['indent']
                        self._last_list_marker_width = _mw
                        self._last_list_content_col = ul['indent'] + _mw
                        return True
                except Exception:
                    count = self._silent_downgrade_count.get('ul_item_in_setext', 0) + 1
                    self._silent_downgrade_count['ul_item_in_setext'] = count
                    _logger.warning("无序列表解析异常，降级为段落", exc_info=True)
                    if count > 5:
                        raise
            return False

        def _handle_star() -> bool:
            if self._handle_abbreviation(stripped):
                return True
            return _handle_setext_or_hr()

        def _handle_display_math() -> bool:
            env_info = _match_display_env(stripped)
            if env_info is not None:
                try:
                    env, end_marker = env_info
                    pos = stripped.find(end_marker)
                    self._flush_paragraph(tokens)
                    self._emit_blockquote_close(tokens)
                    if pos >= 0:
                        # 单行闭合环境（``\begin{align}…\end{align}`` 同行）
                        source = stripped[:pos + len(end_marker)]
                        tokens.append(Token(TokenType.MATH_BLOCK_CLOSE, source,
                                            {"source": source}))
                    else:
                        self._start_math_env(env, stripped, tokens)
                    return True
                except Exception:
                    count = self._silent_downgrade_count.get('display_env', 0) + 1
                    self._silent_downgrade_count['display_env'] = count
                    _logger.warning("显示环境数学块解析异常，降级为段落", exc_info=True)
                    self._state = _State.NORMAL
                    self._math_env_end = None
                    if count > 5:
                        raise
            if len(stripped) == 2 and stripped == r'\[':
                try:
                    self._flush_paragraph(tokens)
                    self._emit_blockquote_close(tokens)
                    self._start_display_math(tokens)
                    return True
                except Exception:
                    count = self._silent_downgrade_count.get('display_math', 0) + 1
                    self._silent_downgrade_count['display_math'] = count
                    _logger.warning("显示数学块解析异常，降级为段落", exc_info=True)
                    if count > 5:
                        raise
            # ★ 单行显示数学 ``\[ ... \]``：同一行给出开闭定界符 → 直接产出闭合
            #   块（源为中间内容）。修复前只有「独占一行的 ``\[``」才开启显示
            #   数学块，单行形态落入段落 → 定界符被转义成字面 ``[ ... ]``
            #   （``\[ x^2 \]`` → ``[ x² ]``），与多行 ``\[`` 块（数学框渲染）
            #   不一致、也与单行 ``$$ ... $$`` 的处理不对称。
            if (len(stripped) > 4 and stripped.startswith(r'\[')
                    and stripped.endswith(r'\]')):
                source = stripped[2:-2].strip()
                if source:
                    try:
                        self._flush_paragraph(tokens)
                        self._emit_blockquote_close(tokens)
                        tokens.append(Token(TokenType.MATH_BLOCK_CLOSE, source,
                                            {"source": source}))
                        return True
                    except Exception:
                        count = self._silent_downgrade_count.get('display_math', 0) + 1
                        self._silent_downgrade_count['display_math'] = count
                        _logger.warning("单行显示数学块解析异常，降级为段落",
                                        exc_info=True)
                        if count > 5:
                            raise
            return False

        def _handle_math_block() -> bool:
            if len(stripped) >= 2 and stripped[:2] == '$$' and _is_only_chars(stripped, '$'):
                try:
                    self._flush_paragraph(tokens)
                    self._emit_blockquote_close(tokens)
                    self._start_math_block(tokens)
                    return True
                except Exception:
                    count = self._silent_downgrade_count.get('math_block', 0) + 1
                    self._silent_downgrade_count['math_block'] = count
                    _logger.warning("数学块解析异常，降级为段落", exc_info=True)
                    if count > 5:
                        raise
            # 单行显示数学 ``$$ ... $$``：同一行给出开闭定界符 → 直接产出闭合块
            # （源为中间内容）。修复前落入段落 → 行内 ``$`` 解析把首尾定界符当
            # 行内数学，多出字面 ``$``（``$$x=1$$`` → ``$x=1$``），与多行
            # ``$$`` 块的渲染（数学框）不一致。
            # ★ 内容中仍有 ``$$``（``$$x$$ and $$y$$`` 两个行内显示公式）时
            #   不按单个显示块处理——否则首尾定界符把两段公式包成一个公式，
            #   中间 ``$$`` 以字面上屏。降级为段落，由行内数学逐个解析。
            inner = stripped[2:-2] if len(stripped) > 4 else ""
            if (len(stripped) > 4 and stripped[:2] == '$$'
                    and stripped.endswith('$$')
                    and not _has_top_level_double_dollar(inner)):
                source = inner.strip()
                if source:
                    try:
                        self._flush_paragraph(tokens)
                        self._emit_blockquote_close(tokens)
                        tokens.append(Token(TokenType.MATH_BLOCK_CLOSE, source,
                                            {"source": source}))
                        return True
                    except Exception:
                        count = self._silent_downgrade_count.get('math_block', 0) + 1
                        self._silent_downgrade_count['math_block'] = count
                        _logger.warning("单行数学块解析异常，降级为段落", exc_info=True)
                        if count > 5:
                            raise
            return False

        def _handle_table() -> bool:
            # ★ 引用块内同样支持表格（引用内块级元素语义）；无分隔行的候选
            #   由 ``_emit_pending_table`` 按 ``parse_borderless_table`` 的强
            #   结构判定容错建表（不足时降级为段落，见 ``_table_pending_bq``）。
            try:
                if _is_table_row(stripped):
                    self._flush_line_block(tokens)
                    if self._bq_in_recursion > 0:
                        self._table_pending_bq = True
                    if len(self._table_pending_rows) >= 100:
                        self._emit_pending_table(tokens)
                    self._table_pending_rows.append(stripped)
                    return True
                # ★ Pandoc line block：``| 行内容``（行内无其他未转义 pipe）。
                #   与表格区分：表格行至少 2 个 pipe（``_is_table_row``）。
                if stripped.startswith('| ') or stripped == '|':
                    body = stripped[1:]
                    if body.startswith(' '):
                        body = body[1:]
                    if '|' not in body.replace('\\|', ''):
                        if self._pending_lines:
                            self._flush_paragraph(tokens)
                        self._line_block_rows.append(body)
                        return True
            except Exception:
                count = self._silent_downgrade_count.get('table', 0) + 1
                self._silent_downgrade_count['table'] = count
                _logger.warning("表格行解析异常，降级为段落", exc_info=True)
                if count > 5:
                    raise
            return False

        def _handle_blockquote() -> bool:
            if _is_blockquote_line(stripped):
                try:
                    # ★ 修复嵌套引用: 在进入 blockquote 前，若不在引用内，
                    # 刷新外部段落缓冲为 PARAGRAPH。
                    # 若已在引用内，延迟到 _parse_blockquote 中按深度变更刷新。
                    if self._pending_lines and not self._bq_active:
                        self._flush_paragraph(tokens)
                    self._parse_blockquote(stripped, tokens)
                    return True
                except Exception:
                    count = self._silent_downgrade_count.get('blockquote', 0) + 1
                    self._silent_downgrade_count['blockquote'] = count
                    _logger.warning("引用块解析异常，降级为段落", exc_info=True)
                    if count > 5:
                        raise
            return False

        def _handle_plus() -> bool:
            try:
                ul = self._try_ul_item(stripped, line)
                if ul is not None:
                    self._flush_paragraph(tokens)
                    self._emit_blockquote_close(tokens)
                    if self._maybe_start_list_block_item(
                            ul['text'], ul['indent'], ul['indent'] + 2,
                            marker={"bullet": True}, tokens=tokens):
                        return True
                    self._update_list_indent(ul['indent'])
                    # 标记显示宽度：符号 + 空格；任务项再加复选框 ``[x] ``（4）
                    _mw = 2 + (4 if ul.get('todo') else 0)
                    tokens.append(Token(TokenType.LIST_ITEM, ul['text'], {
                        "indent": ul['indent'], "depth": len(self._list_indents),
                        "bullet": True, "marker_width": _mw,
                        "todo": ul.get('todo', False),
                        "checked": ul.get('checked', False),
                        "cancelled": ul.get('cancelled', False),
                    }))
                    self._last_token_type = TokenType.LIST_ITEM
                    self._last_list_indent = ul['indent']
                    self._last_list_marker_width = _mw
                    self._last_list_content_col = ul['indent'] + _mw  # "- " marker
                    return True
            except Exception:
                count = self._silent_downgrade_count.get('plus', 0) + 1
                self._silent_downgrade_count['plus'] = count
                _logger.warning("无序列表解析异常，降级为段落", exc_info=True)
                if count > 5:
                    raise
            return False

        def _handle_ordered_list() -> bool:
            try:
                ol = self._try_ol_item(stripped, line)
                if ol is not None:
                    return self._emit_numbered_item(ol, tokens)
            except Exception:
                count = self._silent_downgrade_count.get('ordered_list', 0) + 1
                self._silent_downgrade_count['ordered_list'] = count
                _logger.warning("有序列表解析异常，降级为段落", exc_info=True)
                if count > 5:
                    raise
            return False

        def _handle_example_list() -> bool:
            """Pandoc example list ``(@)`` / ``(@label)``（编号列表语义）。"""
            try:
                item = self._try_example_item(stripped, line)
                if item is not None:
                    return self._emit_numbered_item(item, tokens)
            except Exception:
                count = self._silent_downgrade_count.get('example_list', 0) + 1
                self._silent_downgrade_count['example_list'] = count
                _logger.warning("example list 解析异常，降级为段落", exc_info=True)
                if count > 5:
                    raise
            return False

        def _handle_fenced_admonition() -> bool:
            """``!!! type "title"`` / ``??? type``（MkDocs 风格）告示块。"""
            if first not in ('!', '?'):
                return False
            if stripped[:3] != first * 3:
                return False
            rest = stripped[3:].strip()
            if not rest:
                return False
            parts = rest.split(None, 1)
            atype = parts[0].upper()
            if atype not in _ADMONITION_TYPES:
                return False
            title = ''
            if len(parts) > 1:
                title = parts[1].strip()
                if len(title) >= 2 and title[0] in '"\'' and title[-1] == title[0]:
                    title = title[1:-1]
            self._flush_paragraph(tokens)
            self._emit_blockquote_close(tokens)
            self._start_admonition_block(atype, title, first == '?', tokens)
            return True

        _DISPATCH: dict[str, Callable[..., Any]] = {
            '#': _handle_hash,
            '`': _handle_fence,
            '~': _handle_fence,
            '<': _handle_html,
            '[': _handle_bracket,
            ':': _handle_colon,
            '-': _handle_setext_or_hr,
            '=': _handle_setext_or_hr,
            '*': _handle_star,
            '_': _handle_setext_or_hr,
            '\\': _handle_display_math,
            '$': _handle_math_block,
            '|': _handle_table,
            '>': _handle_blockquote,
            '+': _handle_plus,
            '!': _handle_fenced_admonition,
            '?': _handle_fenced_admonition,
        }

        if first.isdigit():
            return _handle_ordered_list()

        if first == '(' and stripped.startswith('(@'):
            return _handle_example_list()

        handler = _DISPATCH.get(first)
        if handler is not None:
            return handler()
        return False

    # ── Setext 标题 / HR ────────────────────────────────

    def _list_item_prefix_stack(self, line: str) -> list | None:
        """当前行属于列表项内容时返回容器前缀栈（外 → 内）；否则 ``None``。

        列表项内的**块级元素**（标题 / 分隔线 / 嵌套引用…）与段落续行一样
        应缩进到列表内容列。此前标题/分隔线直接 ``_list_indents.clear()``
        并以顶层样式输出（``- a`` 内缩进 2 的 ``# H`` 渲染成顶格 ``H``）。
        前缀栈顺序：外层引用（若有）→ 列表内容缩进。

        ``line`` 的缩进 < 列表内容列时视为列表已结束（返回 ``None``，调用方
        维持既有的清空列表上下文行为）。
        """
        if not self._list_indents or self._last_list_content_col <= 0:
            return None
        indent = self._leading_indent_cols(line)
        if indent < self._last_list_content_col:
            return None
        depth = max(1, len(self._list_indents))
        try:
            mw = max(1, int(self._last_list_marker_width or 2))
        except (TypeError, ValueError):
            mw = 2
        stack: list = []
        if self._bq_active and self._bq_depth_stack:
            stack.append(("bq", max(1, self._bq_depth_stack[-1])))
        stack.append(("list", depth, mw))
        return stack

    def _try_setext_or_hr(self, stripped: str, first: str, tokens: list[Token],
                          line: str = "") -> bool:
        try:
            if len(stripped) < 1:
                return False
            non_space_count = 0
            all_same = True
            for c in stripped:
                if c == ' ':
                    continue
                if c != first:
                    all_same = False
                    break
                non_space_count += 1
            # ★ CommonMark：setext underline 为 **1 个及以上** 的 ``=`` / ``-``
            #   （``Foo\n=\n`` 是 h1、``Foo\n--\n`` 是 h2）。修复前要求 ≥ 3 个
            #   字符，单个/两个的 underline 落到段落（``Setext\n=`` 渲染为两行
            #   字面文本），与 HR 的 ≥3 门槛混淆。分隔线（HR）仍要求 ≥3 个
            #   字符，故此处先按 setext 判定、再按 HR 门槛过滤。
            if all_same and non_space_count >= 1:
                if first in ('=', '-') and self._pending_lines:
                    # CommonMark：setext underline 前的**整个段落**成为标题内容，
                    # 可跨多行（「The setext heading underline can be preceded by
                    # multiple lines of text; the whole paragraph becomes the
                    # heading.」）。修复前要求恰好 1 行，多行时把 underline 误判
                    # 为分隔线——``Foo\nbar\n===`` 渲染为两行正文 + 一条分隔线，
                    # ``===`` 的标题语义完全丢失。
                    if not all(_is_empty_line(ln) for ln in self._pending_lines):
                        level = 1 if first == '=' else 2
                        heading_text = '\n'.join(self._pending_lines)
                        self._pending_lines = []
                        self._pending_raw_lines = []
                        self._pending_para_attrs = None
                        stack = self._list_item_prefix_stack(line)
                        if stack is None:
                            self._list_indents.clear()
                        meta: dict[str, Any] = {"level": level}
                        if stack is not None:
                            meta["prefix_stack"] = stack
                        tokens.append(Token(TokenType.HEADING, heading_text,
                                            meta))
                        return True
                if first == '=':
                    # ★ ``=`` 不是分隔线字符（CommonMark 的 HR 仅 ``-`` / ``*`` /
                    #   ``_``）——无上文段落时整行 ``=====`` 应作为普通段落文本，
                    #   修复前被无条件当作 HR（凭空产生一条分隔线，且
                    #   ``text\\n\\n=====`` 也会误生成 HR）。
                    return False
                if non_space_count < 3:
                    # 单个 / 两个 ``-``（``*`` / ``_`` 同理）不是分隔线
                    return False
                self._flush_paragraph(tokens)
                self._emit_blockquote_close(tokens)
                stack = self._list_item_prefix_stack(line)
                if stack is None:
                    self._list_indents.clear()
                meta = {"prefix_stack": stack} if stack is not None else {}
                tokens.append(Token(TokenType.HR, "", meta))
                return True
            return False
        except Exception:
            _logger.debug("_try_setext_or_hr异常，返回False", exc_info=True)
            return False

    # ── 表格 ─────────────────────────────────────────────

    def _emit_dashed_table(self, tokens: list[Token]) -> None:
        """提交已收集的 Pandoc simple table → TABLE token（失败按段落回退）。"""
        state = self._dashed
        self._dashed = None
        if state is None:
            return
        header, sep, rows = state
        parsed = parse_dashed_table(header, sep, rows)
        if parsed is None:
            all_lines = self._downgrade_table_caption(
                list(header) + [sep] + list(rows))
            tokens.append(Token(TokenType.PARAGRAPH, "\n".join(all_lines)))
            return
        data, aligns = parsed
        tokens.append(Token(TokenType.TABLE, "", {
            "rows": data, "alignments": aligns,
        }))
        self._emit_table_caption(tokens)

    def _start_multiline_table(self, top: str, tokens: list[Token]) -> None:
        """开始收集 Pandoc multiline table（顶边框行）。"""
        self._flush_paragraph(tokens)
        self._emit_blockquote_close(tokens)
        self._list_indents.clear()
        self._multiline_top = top
        self._multiline_header = []
        self._multiline_sep = None
        self._multiline_body = []

    def _reset_multiline(self) -> None:
        self._multiline_top = None
        self._multiline_header = []
        self._multiline_sep = None
        self._multiline_body = []

    def _handle_multiline_line(self, line: str, stripped: str,
                               tokens: list[Token]) -> bool:
        """multiline table 收集中的行处理（返回 True 表示已消费）。"""
        if self._multiline_sep is None:
            if _is_multiline_separator(stripped):
                self._multiline_sep = stripped
                return True
            if not stripped:
                # 分隔行之前出现空行 → 不是表格，回退为分隔线 + 段落
                self._flush_multiline_fallback(tokens)
                return False
            if len(self._multiline_header) >= 50:
                self._flush_multiline_fallback(tokens)
                return False
            self._multiline_header.append(line.rstrip('\n'))
            return True
        if _is_multiline_border(stripped) or _is_dashed_separator(stripped):
            self._emit_multiline_table(tokens)
            return True
        # 正文结束后的新块（空行 + 块级起始标记）→ 提交表格，当前行正常解析
        if (self._multiline_body and not self._multiline_body[-1].strip()
                and self._starts_new_block(stripped)):
            self._emit_multiline_table(tokens)
            return False
        self._multiline_body.append(line.rstrip('\n'))
        return True

    def _emit_multiline_table(self, tokens: list[Token]) -> None:
        """提交已收集的 multiline table（失败回退为分隔线 + 段落）。"""
        top = self._multiline_top
        headers = list(self._multiline_header)
        sep = self._multiline_sep
        body = list(self._multiline_body)
        self._reset_multiline()
        parsed = parse_multiline_table(headers, sep, body) if sep else None
        if parsed is not None:
            rows, aligns = parsed
            tokens.append(Token(TokenType.TABLE, "", {
                "rows": rows, "alignments": aligns,
            }))
            self._emit_table_caption(tokens)
            return
        self._emit_multiline_fallback_data(top, headers, sep, body, tokens)

    def _flush_multiline_fallback(self, tokens: list[Token]) -> None:
        top = self._multiline_top
        headers = list(self._multiline_header)
        sep = self._multiline_sep
        body = list(self._multiline_body)
        self._reset_multiline()
        self._emit_multiline_fallback_data(top, headers, sep, body, tokens)

    @staticmethod
    def _emit_multiline_fallback_lines(lines: list[str], tokens: list[Token]) -> None:
        """回退输出候选行：长横线按分隔线、其余按段落（空行保留）。"""
        para: list[str] = []

        def _flush_para() -> None:
            if para:
                tokens.append(Token(TokenType.PARAGRAPH, "\n".join(para)))
                para.clear()

        for raw in lines:
            if not str(raw).strip():
                _flush_para()
                tokens.append(Token(TokenType.EMPTY_LINE))
                continue
            if _is_multiline_border(raw):
                _flush_para()
                tokens.append(Token(TokenType.HR))
                continue
            _s = str(raw).strip()
            if (len(_s) >= 3 and all(ch in '- ' for ch in _s)
                    and _s.count('-') >= 3):
                _flush_para()
                tokens.append(Token(TokenType.HR))
                continue
            para.append(raw)
        _flush_para()

    def _emit_multiline_fallback_data(self, top: str | None, headers: list[str],
                                      sep: str | None, body: list[str],
                                      tokens: list[Token]) -> None:
        """multiline table 候选未成立 → 顶边框按分隔线、其余按段落输出。"""
        lines = list(headers)
        if sep:
            lines.append(sep)
        lines.extend(body)
        while lines and not lines[-1].strip():
            lines.pop()
        lines = self._downgrade_table_caption(lines)
        if top:
            tokens.append(Token(TokenType.HR))
        self._emit_multiline_fallback_lines(lines, tokens)

    def _emit_grid_table(self, tokens: list[Token]) -> None:
        """提交已收集的 Grid table 行 → TABLE token（解析失败按段落，不丢内容）。"""
        lines = self._grid_lines
        bq_depth = self._grid_bq_depth
        self._grid_lines = None
        self._grid_bq_depth = 0
        if not lines:
            return
        parsed = parse_grid_table(lines)
        if parsed is None:
            tok = Token(TokenType.PARAGRAPH,
                        "\n".join(self._downgrade_table_caption(lines)))
            if bq_depth > 0:
                tok.meta["bq_depth"] = bq_depth
            tokens.append(tok)
            return
        rows, aligns = parsed
        meta = {"rows": rows, "alignments": aligns}
        if bq_depth > 0:
            meta["bq_depth"] = bq_depth
        tokens.append(Token(TokenType.TABLE, "", meta))
        self._emit_table_caption(tokens)

    def _start_table(self, sep_line: str, tokens: list[Token]):
        self._table_alignments = _parse_table_alignments(sep_line)
        self._table_pending_bq = False
        # ★ 顺序修复：表格 header 候选行之前若仍有未完成段落（``_pending_lines``
        #   尚未发射），先刷出该段落——否则表格会先于更早的段落行上屏
        #   （内容顺序错乱）。GFM 语义上表格不中断段落，此处保守拆分为
        #   「段落 + 表格」，保证内容完整且顺序正确。
        if self._pending_lines:
            self._flush_paragraph(tokens)
        num_cols = len(self._table_alignments)
        if self._table_pending_rows:
            header_cells = _parse_table_row(self._table_pending_rows[0])
            if len(header_cells) > num_cols:
                self._table_rows = [header_cells[:num_cols]]
            else:
                self._table_rows = [header_cells]
            for row_str in self._table_pending_rows[1:]:
                row_cells = _parse_table_row(row_str)
                self._table_rows.append((row_cells + [''] * num_cols)[:num_cols])
            self._table_pending_rows.clear()
        else:
            self._table_rows = []
        self._state = _State.TABLE_ACTIVE

    # ── 表格表注（前置暂存 / 后置识别） ──────────────────

    @staticmethod
    def _line_may_start_table(stripped: str) -> bool:
        """该行是否**可能**开始表格（前置表注判定用，允许后续回退）。

        只做保守前判：以 ``|`` / ``+`` 开头、含未转义 ``|``、或为 Pandoc
        simple/multiline table 的分隔行/顶边框。误判的代价仅是表注稍后按
        段落输出（内容不丢），因此宁可放宽。
        """
        if not stripped:
            return False
        if stripped[0] in '|+':
            return True
        if '|' in stripped.replace('\\|', ''):
            return True
        return (_is_dashed_separator(stripped)
                or _is_multiline_border(stripped))

    def _emit_table_caption(self, tokens: list[Token]) -> None:
        """表格发射后追加暂存的前置表注（无暂存时无动作）。"""
        caption = self._pending_table_caption
        if caption is None:
            return
        self._pending_table_caption = None
        tokens.append(Token(TokenType.TABLE_CAPTION, caption))

    def _downgrade_table_caption(self, lines: list[str]) -> list[str]:
        """表格候选回退为段落时，把暂存表注并入段首（保持原文顺序）。"""
        caption = self._pending_table_caption
        if caption is None:
            return lines
        self._pending_table_caption = None
        return [caption] + list(lines)

    def _emit_table(self, tokens: list[Token]):
        if self._table_rows and self._table_alignments:
            tokens.append(Token(TokenType.TABLE, "", {
                "rows": self._table_rows,
                "alignments": self._table_alignments,
            }))
            self._emit_table_caption(tokens)
        self._table_rows = []
        self._table_alignments = []
        self._table_pending_rows.clear()
        self._table_pending_bq = False
        self._state = _State.NORMAL

    def _flush_line_block(self, tokens: list[Token]) -> None:
        """刷出收集中的 Pandoc line block（逐行保留，以换行连接为段落）。"""
        rows = self._line_block_rows
        if not rows:
            return
        self._line_block_rows = []
        tokens.append(Token(TokenType.PARAGRAPH, "\n".join(rows)))

    @staticmethod
    def _as_pandoc_line_block(rows: list[str]) -> list[str] | None:
        """表格候选行 → Pandoc line block 内容行（非行块返回 None）。

        条件：每行以 ``|`` 开头（可跟一个空格），且去掉行首 ``|`` 后**没有
        其他未转义 ``|``**——``| line one`` / ``| line two`` 是行块；
        ``| a | b |`` 含内部 pipe，保持原有段落/表格候选语义。
        """
        if not rows:
            return None
        bodies: list[str] = []
        for raw in rows:
            s = raw.strip()
            if not s.startswith('|'):
                return None
            body = s[1:]
            if body.startswith(' '):
                body = body[1:]
            if '|' in body.replace('\\|', ''):
                return None
            bodies.append(body)
        return bodies

    def _emit_pending_table(self, tokens: list[Token]):
        """提交流式缓冲的表格候选行（容错建表 / 降级为段落）。

        ★ 容错建表（无分隔行）：GFM 要求表格必须有 delimiter row
        （``|---|``），出现分隔行时由 ``_start_table`` 直接建表——**不会**
        走到本方法。但模型输出经常漏写分隔行，若统一降级为段落，整张表会
        显示成一排 ``|`` 文本，且与流式预览的表格形态在提交瞬间跳变。因此
        本方法先尝试 ``parse_borderless_table`` 的**强结构**判定（≥2 行、
        每行首尾未转义 ``|``、表头 ≥2 列、数据行按 GFM 归一化）：成立即
        按 TABLE 提交，否则按段落降级。

        ★ 顺序修复（内容错乱）：降级为段落时**必须与既有段落缓冲
        （``_pending_lines``）保持先后顺序**——修复前直接 ``append``
        PARAGRAPH Token，而更早的段落行仍挂在 ``_pending_lines`` 中，导致
        「含 ``|`` 的行先上屏、其前面的段落行后上屏」（如「A 行\\n"
        "a || b\\nc 行」渲染为 "a || b" 在前、"A 行" 在后）。现将降级行
        按序并入 ``_pending_lines``（无段落缓冲时才直接发射单个 PARAGRAPH，
        多行以内嵌换行保持同一段落语义）。

        已有未完成段落时不建表——GFM 表格不能中断段落（与 ``_start_table``
        的「段落 + 表格」保守拆分口径一致，保证内容顺序正确）。
        """
        self._table_pending_bq = False
        rows = self._table_pending_rows
        self._table_pending_rows = []
        if not rows:
            return
        # 前置表注（``Table: 说明``）同样降级为普通段落，保持在候选行之前。
        caption = self._pending_table_caption
        if caption is not None:
            self._pending_table_caption = None
        # ★ Pandoc line block（``| 行内容``）：每行以 ``| `` 开头且行内没有
        #   其他未转义 ``|``（避免把 ``| a | b |`` 这类表格候选误判为行块）。
        #   行块保留逐行语义 → 以换行连接为段落内容（渲染层按 ``\n`` 分行）。
        line_block = self._as_pandoc_line_block(rows)
        if line_block is not None:
            if caption is not None:
                tokens.append(Token(TokenType.PARAGRAPH, caption))
            if self._pending_lines:
                self._pending_lines.extend(line_block)
            else:
                tokens.append(Token(TokenType.PARAGRAPH, "\n".join(line_block)))
            return
        # ── 无分隔行的强结构表格候选：容错建表（见方法 docstring）──
        # 与前缀 ``_start_table`` 同一口径：有未完成段落时不建表（表格不能
        # 中断段落），候选行按序并入该段落。
        if not self._pending_lines:
            parsed = parse_borderless_table(rows)
            if parsed is not None:
                self._table_rows, self._table_alignments = parsed
                self._emit_table(tokens)
                if caption is not None:
                    # 前置表注：与「表格后紧跟 ``Table:``」同一渲染语义
                    tokens.append(Token(TokenType.TABLE_CAPTION, caption))
                return
        if caption is not None:
            rows = [caption] + rows
        if self._pending_lines:
            # 既有段落缓冲：按顺序并入（由后续 flush 统一发射，顺序不变）
            self._pending_lines.extend(rows)
            return
        # 无段落缓冲：单行原样、多行以内嵌换行保持「同一段落」语义
        tokens.append(Token(TokenType.PARAGRAPH,
                            rows[0] if len(rows) == 1 else '\n'.join(rows)))

    # ── Fenced 告示（`!!!` / `???`） ───────────────────

    def _start_admonition_block(self, atype: str, title: str,
                                collapsible: bool, tokens: list[Token]):
        """开启 ``!!! type "title"``（或 ``??? type`` 可折叠）告示块。"""
        self._state = _State.ADMONITION_BLOCK
        self._admonition_type = atype
        self._adm_title = title
        self._adm_collapsible = collapsible
        # ``???`` 语义为「可折叠且初始折叠」——与既有 ``▸`` 指示符一致。
        self._adm_collapsed = collapsible
        self._block_lines = []
        self._adm_pending_blanks = 0
        tokens.append(Token(TokenType.ADMONITION_OPEN, "", {
            "type": atype, "title": title, "collapsible": collapsible,
            "collapsed": collapsible,
            "depth": 1, "fenced": True,
        }))

    def _emit_admonition_block_close(self, tokens: list[Token]):
        """关闭 ``!!!`` 告示块（正文行已由 ADMONITION_LINE 输出/缓冲）。

        ``head_text`` 恒为空：fenced 风格（``!!! type`` / ``??? type``）的头部
        标题只来自**同行文本**（``!!! type Title`` → ``meta["title"]``）。修复前
        无同行标题时把**正文首行**提升为 head_text——ANSI 路径首行既作头部又
        作正文（单行正文重复显示；多行正文首行被吞成标题且原始 markdown 泄漏：
        ``- a`` / ``## h`` / ` ```py `），与历史实现（不使用 head_text）不一致。
        """
        body_lines = list(self._block_lines)
        # 去掉尾部空行（正文空行保留用于分隔多段；尾部空行是块结束/文档结束
        # 的产物，渲染出来会多一个无意义空行）
        while body_lines and not body_lines[-1].strip():
            body_lines.pop()
        title = self._adm_title
        meta: dict = {
            "type": self._admonition_type, "title": title,
            "collapsible": self._adm_collapsible, "depth": 1, "fenced": True,
            "collapsed": self._adm_collapsed,
            "head_text": "",
        }
        # 正文以完整 Markdown 语义子解析（列表/代码/引用…），渲染层整体
        # 缩进渲染（与 ``<details>`` 正文同一机制）。
        body_tokens = self._parse_sub_blocks(body_lines) if body_lines else []
        if body_tokens:
            meta["body_tokens"] = body_tokens
        if body_lines:
            meta["body_lines"] = body_lines
        tokens.append(Token(TokenType.ADMONITION_CLOSE, "", meta))
        # ★ 块结束时空行定性：尾随空行在块结束前被「暂存」（见
        #   ``_adm_pending_blanks``）——后续行是缩进正文时已补发为正文空行，
        #   走到这里说明空行属于**块后的分段空行**（告示与后续段落 / 下一个
        #   块的间隔）。修复前空行被并入正文、关闭时又被裁掉，告示与后续
        #   段落紧贴（``■ NOTE`` / ``    body`` / ``后`` 三行无空行）。
        #   文档结尾处的这个空行由 ``TokenStreamOptimizer`` 作为尾部空行丢弃。
        if self._adm_pending_blanks > 0:
            tokens.append(Token(TokenType.EMPTY_LINE))
            self._adm_pending_blanks = 0
        self._state = _State.NORMAL
        self._adm_title = ''
        self._adm_collapsible = False
        self._adm_collapsed = False
        self._block_lines = []

    def _emit_admonition_close_ref(self, tokens: list[Token]) -> None:
        """关闭引用风格告示（``> [!TYPE]``）：正文以 Markdown 语义子解析。

        ``_adm_head_text`` 为 ``[!TYPE]`` 同行文本（渲染为头部标题，可能为
        空）；``_block_lines`` 为正文行——经子解析器产出完整块级 Token
        （列表 / 代码块 / 引用 / 嵌套告示…），挂到 CLOSE 的
        ``meta["body_tokens"]``，渲染层整体缩进渲染；``meta["body_lines"]``
        保留原始行供流式预览逐行渲染。
        """
        atype = self._admonition_type
        head_text = self._adm_head_text
        collapsible = self._adm_collapsible
        collapsed = self._adm_collapsed
        body_lines = list(self._block_lines)
        self._block_lines = []
        self._in_admonition = False
        self._admonition_type = ''
        self._adm_head_text = ''
        self._adm_depth = 1
        self._adm_collapsible = False
        self._adm_collapsed = False
        meta: dict = {
            "type": atype, "depth": 1, "head_text": head_text,
            "collapsible": collapsible, "collapsed": collapsed,
        }
        if body_lines:
            body_tokens = self._parse_sub_blocks(body_lines)
            if body_tokens:
                meta["body_tokens"] = body_tokens
            meta["body_lines"] = body_lines
        tokens.append(Token(TokenType.ADMONITION_CLOSE, "", meta))

    # ── 引用块 ──────────────────────────────────────────

    @staticmethod
    def _strip_bq_levels(stripped: str, levels: int) -> str:
        """剥离行首**恰好 ``levels`` 层**引用前缀（其余 ``>`` 保留为正文）。

        告示标记行位于嵌套引用中时（``> > [!NOTE]``），后续正文行同样带
        ``levels`` 层 ``>`` 前缀；剥掉这些层后，正文内部的更深引用前缀
        （``> > quoted`` 的第 3 层）仍保留，交由正文子解析渲染为嵌套引用。
        """
        s = _strip_left(stripped)
        i = 0
        n = len(s)
        depth = 0
        while i < n and depth < levels:
            ch = s[i]
            if ch == '>':
                depth += 1
                i += 1
                if i < n and s[i] == ' ':
                    i += 1
                continue
            if ch == ' ':
                i += 1
                continue
            break
        return s[i:]

    def _parse_blockquote(self, stripped: str, tokens: list[Token]):
        if not _is_blockquote_line(stripped):
            return
        if self._bq_in_recursion >= 50:
            self._handle_paragraph_line(stripped + '\n', tokens)
            return
        depth = 0
        in_gt = True
        gt_text = ''
        space_skipped = False
        for ch in stripped:
            if in_gt and ch == '>':
                depth += 1
                space_skipped = False
                continue
            if in_gt and ch == ' ' and not space_skipped:
                # CommonMark：``>`` 后最多跳过一个空格，其余空格属于内容
                # （保留缩进 → 引用内的缩进代码块 / 列表项内块级容器可识别）
                space_skipped = True
                continue
            in_gt = False
            gt_text += ch
        inner_stripped = gt_text.strip()
        inner_has_gt = inner_stripped.startswith('>')
        marker = _parse_admonition_marker(inner_stripped)
        if marker is not None:
            adm_type, adm_text, collapsible, collapsed = marker
            if self._in_admonition:
                tokens.append(Token(TokenType.ADMONITION_CLOSE, "",
                                    {"type": self._admonition_type}))
            if self._bq_active:
                self._emit_blockquote_close(tokens)
            self._in_admonition = True
            self._admonition_type = adm_type
            self._adm_head_text = adm_text
            self._adm_depth = max(1, depth)
            self._adm_collapsible = collapsible
            self._adm_collapsed = collapsed
            self._block_lines = []  # 正文行（head 另存 _adm_head_text）
            tokens.append(Token(TokenType.ADMONITION_OPEN, adm_text, {
                "type": adm_type, "depth": depth,
                "collapsible": collapsible, "collapsed": collapsed,
            }))
            return
        if self._in_admonition:
            if inner_has_gt:
                # 告示位于**嵌套引用**内：正文行仍带下一层 ``>`` 前缀。
                # 不能把 ``> body`` 原样 append 进正文（会被子解析成引用块，
                # 渲染出多余的 ``│``），继续按引用层递归剥离，正文归属告示。
                self._bq_in_recursion += 1
                _mark_inner = len(tokens)
                try:
                    self._parse_normal_line(gt_text + '\n', tokens)
                finally:
                    self._bq_in_recursion -= 1
                    self._mark_bq_depth(tokens, _mark_inner, depth)
                return
            self._block_lines.append(gt_text.strip())  # 供流式预览
            tokens.append(Token(TokenType.ADMONITION_LINE, gt_text.strip(),
                                {"depth": depth, "type": self._admonition_type}))
            return
        if not self._bq_active:
            self._flush_paragraph(tokens)
            tokens.append(Token(TokenType.BLOCKQUOTE_OPEN, "",
                                {"depth": depth}))
            self._bq_active = True
            self._bq_depth_stack = [depth]
        elif depth > self._bq_depth_stack[-1]:
            # ★ 修复嵌套引用: 深度增加前将待定段落刷新为当前深度的 BLOCKQUOTE_LINE
            old_depth = self._bq_depth_stack[-1]
            if self._pending_lines:
                content = '\n'.join(self._pending_lines)
                self._pending_lines.clear()
                self._pending_raw_lines.clear()
                tokens.append(Token(TokenType.BLOCKQUOTE_LINE, content,
                                    {"depth": old_depth}))
            tokens.append(Token(TokenType.BLOCKQUOTE_OPEN, "",
                                {"depth": depth}))
            self._bq_depth_stack.append(depth)
        elif depth < self._bq_depth_stack[-1]:
            # ★ 修复嵌套引用: 深度减小前将待定段落刷新为当前深度的 BLOCKQUOTE_LINE
            old_depth = self._bq_depth_stack[-1]
            if self._pending_lines:
                content = '\n'.join(self._pending_lines)
                self._pending_lines.clear()
                self._pending_raw_lines.clear()
                tokens.append(Token(TokenType.BLOCKQUOTE_LINE, content,
                                    {"depth": old_depth}))
            while self._bq_depth_stack and depth < self._bq_depth_stack[-1]:
                prev = self._bq_depth_stack.pop()
                tokens.append(Token(TokenType.BLOCKQUOTE_CLOSE, "",
                                    {"depth": prev}))
            if not self._bq_depth_stack:
                self._bq_active = False
        elif inner_has_gt:
            # ★ 嵌套引用：深度增加前将待定段落刷新为当前深度的 BLOCKQUOTE_LINE
            old_depth = self._bq_depth_stack[-1]
            if self._pending_lines:
                content = '\n'.join(self._pending_lines)
                self._pending_lines.clear()
                self._pending_raw_lines.clear()
                tokens.append(Token(TokenType.BLOCKQUOTE_LINE, content,
                                    {"depth": old_depth}))
            # ★ 列表项内的嵌套引用（``> - a`` 后的 ``>   > b``）：交给子解析
            #   完整处理，并把「外层引用 + 列表内容缩进」写入 prefix_stack。
            #   修复前此处预开内层 BLOCKQUOTE_OPEN 后把仍有 ``>`` 的文本再次
            #   递归——内部按相对深度 1 计算与外层栈（[1, 2]）冲突，弹出内层、
            #   正文被列表续行吸收，内层引用前缀 ``│`` 丢失（``>   > b`` 渲染
            #   为 ``│   b``）。子解析不预开内层，交由它按真实 ``>`` 建引用块。
            stack = self._list_item_prefix_stack(gt_text + '\n')
            if stack is not None:
                # 剥离列表内容列缩进后再子解析：``gt_text`` 为 ``    > - c``
                # 时（嵌套列表内的引用），保留 4 空格会被子解析当成缩进代码
                # 块（``> - c`` 原样进代码）；lstrip 后 ``> - c`` 正确识别为
                # 引用内列表，列表内容缩进由 prefix_stack 统一补。
                sub = self._parse_sub_blocks([gt_text.lstrip()])
                for tok in sub:
                    inner = tok.meta.get('prefix_stack')
                    inner = list(inner) if isinstance(inner, (list, tuple)) else []
                    tok.meta['prefix_stack'] = stack + inner
                tokens.extend(sub)
                return
            new_depth = depth + 1
            tokens.append(Token(TokenType.BLOCKQUOTE_OPEN, "",
                                {"depth": new_depth}))
            self._bq_depth_stack.append(new_depth)
        if not gt_text.strip():
            # ★ 引用块内的显式空行（``> a`` / ``>`` / ``> b``）：段落在此结束，
            #   但仍属于引用块——发射一个空内容的 BLOCKQUOTE_LINE（渲染层输出
            #   ``│`` 边框行）。修复前该行走 ``_parse_normal_line`` 的空行路径，
            #   产出无前缀 EMPTY_LINE，引用框在段落之间断裂。
            cur_depth = self._bq_depth_stack[-1] if self._bq_depth_stack else depth
            if self._pending_lines:
                content = '\n'.join(self._pending_lines)
                self._pending_lines.clear()
                self._pending_raw_lines.clear()
                tokens.append(Token(TokenType.BLOCKQUOTE_LINE, content,
                                    {"depth": cur_depth}))
            tokens.append(Token(TokenType.BLOCKQUOTE_LINE, "",
                                {"depth": cur_depth, "blank": True}))
            return
        self._bq_in_recursion += 1
        _mark = len(tokens)
        try:
            inner_line = gt_text + '\n'
            self._parse_normal_line(inner_line, tokens)
        finally:
            self._bq_in_recursion -= 1
            self._mark_bq_depth(tokens, _mark, depth)

    #: 自带引用前缀的 Token 类型（不额外叠加 bq_depth 前缀）
    _BQ_NO_PREFIX_TYPES: frozenset = frozenset({
        TokenType.BLOCKQUOTE_OPEN,
        TokenType.BLOCKQUOTE_LINE,
        TokenType.BLOCKQUOTE_CLOSE,
    })

    def _mark_bq_depth(self, tokens: list[Token], mark: int,
                       depth: int) -> None:
        """给引用块内新产出的 Token 标记 ``bq_depth``（渲染时补 ``│`` 前缀）。

        引用块内的块级元素（列表 / 代码块 / 表格 / 标题 …）此前无引用前缀，
        与引用正文视觉断裂。标记深度后由渲染层统一补齐前缀（``setdefault``
        保证内层递归的更深深度不被外层覆盖）。

        ★ 容器前缀栈（``prefix_stack``）：列表与引用可相互嵌套，仅靠两个
        独立深度无法还原「列表内引用」与「引用内列表」相反的前缀顺序。此处
        把引用片段按**外层优先**写入栈（已有引用片段时只更新其深度，避免
        每层递归重复叠加）。
        """
        if depth <= 0:
            return
        for tok in tokens[mark:]:
            if tok.type in self._BQ_NO_PREFIX_TYPES:
                if tok.type is TokenType.BLOCKQUOTE_CLOSE:
                    # 引用块已关闭：其后产出的 Token（如紧随的顶层标题/列表）
                    # 不属于引用内容，不得补 ``│`` 前缀。修复前本行产出**全部**
                    # Token 都被标记——``> foo\n# h`` 的标题被误加引用前缀。
                    break
                continue
            meta = tok.meta
            if meta is None:
                continue
            prev_depth = 0
            try:
                prev_depth = int(meta.get("bq_depth", 0) or 0)
            except (TypeError, ValueError):
                prev_depth = 0
            effective = max(prev_depth, depth)
            meta["bq_depth"] = effective
            stack = meta.get("prefix_stack")
            stack = list(stack) if isinstance(stack, (list, tuple)) else []
            replaced = False
            for i, item in enumerate(stack):
                if (isinstance(item, (list, tuple)) and item
                        and item[0] == "bq"):
                    try:
                        old = int(item[1])
                    except (IndexError, TypeError, ValueError):
                        old = 0
                    stack[i] = ("bq", max(old, effective))
                    replaced = True
                    break
            if not replaced:
                stack.insert(0, ("bq", effective))
            meta["prefix_stack"] = stack

    def _emit_blockquote_close(self, tokens: list[Token]):
        if not self._bq_active:
            return
        if self._bq_in_recursion > 0:
            return
        # ★ 修复嵌套引用: 将待定段落刷新为当前深度的 BLOCKQUOTE_LINE
        if self._pending_lines:
            depth = self._bq_depth_stack[-1] if self._bq_depth_stack else 1
            content = '\n'.join(self._pending_lines)
            self._pending_lines.clear()
            self._pending_raw_lines.clear()
            tokens.append(Token(TokenType.BLOCKQUOTE_LINE, content,
                                {"depth": depth}))
        while self._bq_depth_stack:
            depth = self._bq_depth_stack.pop()
            tokens.append(Token(TokenType.BLOCKQUOTE_CLOSE, "",
                                {"depth": depth}))
        self._bq_active = False
        # ★ 引用块内的列表上下文随引用结束（引用内缩进列表不应泄漏到引用
        #   之后的顶层缩进代码/段落判定——``> - a\n> - b\n\n    代码`` 的
        #   缩进代码必须回到顶层识别）。
        self._clear_list_context()

    # ── 列表缩进 ────────────────────────────────────────

    @staticmethod
    def _leading_indent_cols(line: str) -> int:
        """行首缩进的显示列数（空格 1 列、Tab 4 列）。"""
        cols = 0
        for ch in line:
            if ch == ' ':
                cols += 1
            elif ch == '\t':
                cols += 4
            else:
                break
        return cols

    @staticmethod
    def _looks_like_block_html(stripped: str) -> bool:
        """行是否以块级 HTML 起始标签开头（``<div>`` / ``<ul>`` / ``</table>``…）。"""
        if len(stripped) < 3 or stripped[0] != '<':
            return False
        i = 1
        if stripped[i] == '/':
            i += 1
        start = i
        n = len(stripped)
        while i < n and (stripped[i].isalnum() or stripped[i] in '-:'):
            i += 1
        if i == start:
            return False
        return stripped[start:i].lower() in _BLOCK_HTML_TAGS

    def _may_start_list_block(self, stripped: str) -> bool:
        """剥离缩进后的行是否开启列表项内的**块级容器**。

        仅识别行首即可确定的块级标记（围栏代码块 / 引用 / 表格 / HTML 块 /
        数学块 / 容器块）——嵌套列表标记与普通文本续行保持既有缩进逻辑
        （``_update_list_indent`` + 续行 Token），避免双重缩进。
        """
        if not stripped:
            return False
        first = stripped[0]
        if first in ('`', '~') and _is_code_fence_line(stripped):
            return True
        if first == '>' and _is_blockquote_line(stripped):
            return True
        if first == '|':
            return True
        if first == '+' and _is_grid_table_border(stripped):
            # Pandoc grid table 边界（列表项内也作为块级容器整体收集）
            return True
        if first == '-' and _is_multiline_border(stripped):
            # Pandoc multiline table 顶/底边框
            return True
        if first == '$' and stripped.startswith('$$'):
            return True
        if stripped == r'\[':
            return True
        if stripped.startswith(':::') or stripped.startswith('!!!') \
                or stripped.startswith('???'):
            return True
        if first == '<' and self._looks_like_block_html(stripped):
            return True
        return False

    def _emit_numbered_item(self, ol: dict, tokens: list[Token]) -> bool:
        """发射编号列表项（有序列表 / Pandoc example list 共用）。

        ``ol`` 由 ``_try_ol_item`` / ``_try_example_item`` 产出，字段一致：
        ``text`` / ``indent`` / ``number`` / ``marker_width`` 等。
        """
        self._flush_paragraph(tokens)
        self._emit_blockquote_close(tokens)
        marker_width = ol.get('marker_width', len(str(ol['number'])) + 2)
        if ol.get('todo'):
            marker_width += 4  # 复选框 ``[x] ``
        if self._maybe_start_list_block_item(
                ol['text'], ol['indent'], ol['indent'] + marker_width,
                marker={
                    "bullet": False, "number": ol['number'],
                    "delimiter": ol.get('delimiter', '.'),
                }, tokens=tokens):
            return True
        self._update_list_indent(ol['indent'])
        tokens.append(Token(TokenType.LIST_ITEM, ol['text'], {
            "indent": ol['indent'], "depth": len(self._list_indents),
            "bullet": False, "number": ol['number'],
            "marker_width": marker_width,
            "start": ol.get('start', ol['number']),
            "todo": ol.get('todo', False),
            "checked": ol.get('checked', False),
            "cancelled": ol.get('cancelled', False),
            "delimiter": ol.get('delimiter', '.'),
        }))
        self._last_token_type = TokenType.LIST_ITEM
        self._last_list_indent = ol['indent']
        self._last_list_marker_width = marker_width
        self._last_list_content_col = ol['indent'] + marker_width
        return True

    def _maybe_start_list_block_item(self, text: str, indent: int,
                                     content_col: int,
                                     marker: dict | None = None,
                                     tokens: list[Token] | None = None,
                                     force: bool = False) -> bool:
        """列表项内容本身以块级容器起始时，转入列表项内块级容器收集模式。

        CommonMark 的列表项内容是**块级内容**：``- ```\n  code\n  ``` `` 三行
        同属列表项内的一个代码块，``- | a | b |\n  |---|---|`` 是列表项内的
        表格，``- > quote`` 是列表项内的引用。修复前仅「列表项之后的缩进行」
        才进入块级容器收集（``_handle_list_block_line``），首行内容固定按列表项
        **文本**渲染，导致：

          - ``- ``` `` 首行成为文本、闭合围栏行被当作新的围栏打开 →
            预览/提交多出一个闭合围栏（结构错乱）；
          - 列表项内表格 / 引用不成块（渲染为字面 ``| a | b |`` / ``> quote``）。

        ``force=True``：调用方已确认内容为块级结构（定义列表正文），跳过内部
        ``_may_start_list_block`` 判定（该判定不覆盖 ``- a`` 这类嵌套列表标记）。

        命中时返回 ``True``——调用方不再产出 LIST_ITEM token，本行内容成为块级
        容器的首行，容器在缩进回退时整体子解析（``_flush_list_block``）。
        """
        if not (force or self._may_start_list_block(text)
                or text[:4] == '    ' or (text and text[0] == '\t')):
            return False
        self._update_list_indent(indent)
        self._last_token_type = TokenType.LIST_ITEM
        self._last_list_indent = indent
        self._last_list_content_col = content_col
        # 标记显示宽度（内容列 - 缩进列）：渲染层据此把续行/嵌套块对齐内容列
        self._last_list_marker_width = max(2, content_col - indent)
        # ★ 列表项标记行：内容整体是块级容器（``- ``` `` / ``- > q`` / 表格）时
        #   列表项自身的 ``•`` / ``1.`` 仍须显示——发射一个空内容 LIST_ITEM，
        #   容器行由其后的块级 Token 渲染（统一缩进到内容列）。
        marker_meta = dict(marker or {"bullet": True})
        marker_meta.setdefault("indent", indent)
        marker_meta.setdefault("depth", len(self._list_indents))
        marker_meta.setdefault("marker_width", max(2, content_col - indent))
        self._list_block_marker = marker_meta
        if tokens is not None:
            tokens.append(Token(TokenType.LIST_ITEM, "",
                                dict(marker_meta)))
        self._list_block_active = True
        # 容器内后续行按**列表内容列**剥离（``- ``` `` 的代码内容从第 2 列起）。
        self._list_block_indent = content_col
        self._list_block_lines = [text]
        return True

    def _handle_list_block_line(self, line: str, stripped: str,
                                tokens: list[Token]) -> bool:
        """列表项内的块级容器行（缩进 ≥ 列表内容列）→ 收集 / 子解析。

        返回 True 表示该行已被消费（不进入常规块级分派）。收集到的行在缩进
        回退时整体交给子解析器（完整块级语法，含嵌套引用/代码/表格），产出
        Token 统一标记 ``list_indent``，渲染层据此补列表内容缩进前缀。
        """
        content_col = self._last_list_content_col
        if content_col <= 0:
            return False
        if self._bq_active and stripped[0] == '>' and _is_blockquote_line(stripped):
            # 引用块内的行交给引用递归处理（内层剥离前缀后再次进入本方法），
            # 此处按原样行计算缩进会把 ``>`` 当顶层 → 误清列表上下文。
            # 注意：`- 项` 后的缩进引用行（列表项内的引用）不属此列——
            # ``_bq_active`` 为假时正常走列表项内块级收集。
            return False
        indent = self._leading_indent_cols(line)
        if self._list_block_active:
            if not stripped:
                self._list_block_lines.append('')
                return True
            if indent >= content_col:
                pad = min(self._list_block_indent, indent)
                self._list_block_lines.append(line[pad:].rstrip('\n'))
                return True
            self._flush_list_block(tokens)
            self._reset_list_context_if_needed(stripped)
            return False
        if not stripped or indent < content_col:
            if stripped and indent < content_col:
                # 懒续行候选（CommonMark lazy continuation：缩进不足但上一行是
                # 列表项行、本行非块起始）→ **保留**列表上下文，交由
                # ``_parse_normal_line`` 的续行分支吸收为列表项内容；其余情况
                # 仍按既有逻辑清空上下文（列表已结束）。
                if not (self._prev_emitted_type is TokenType.LIST_ITEM
                        and not self._starts_new_block(stripped)):
                    self._reset_list_context_if_needed(stripped)
            return False
        if not self._may_start_list_block(stripped):
            return False
        self._list_block_active = True
        self._list_block_indent = indent
        self._list_block_lines = [line[indent:].rstrip('\n')]
        return True

    def _flush_list_block(self, tokens: list[Token]) -> None:
        """把收集到的列表项内块级内容子解析为 Token（标记 ``list_indent``）。"""
        lines = self._list_block_lines
        self._list_block_active = False
        self._list_block_lines = []
        self._list_block_marker = None
        if not lines:
            return
        while lines and not lines[0].strip():
            lines.pop(0)
        while lines and not lines[-1].strip():
            lines.pop()
        if not lines:
            return
        sub = self._parse_sub_blocks(lines)
        list_indent = max(0, self._last_list_indent)
        depth = max(1, len(self._list_indents) or 1)
        try:
            marker_width = max(1, int(self._last_list_marker_width or 2))
        except (TypeError, ValueError):
            marker_width = 2
        for tok in sub:
            # 渲染层据此补「列表内容缩进前缀」（层级 + 标记宽度）；``list_indent``
            # 为兼容旧调用面保留的源前导空白列数。
            tok.meta.setdefault('list_indent', list_indent)
            tok.meta.setdefault('list_depth', depth)
            tok.meta.setdefault('list_marker_width', marker_width)
            # ★ 容器前缀栈：外层列表片段**前插**到子解析器已有的容器栈之前
            #   （子解析内部可能还有引用/嵌套列表，顺序为「外 → 内」）。
            stack = tok.meta.get('prefix_stack')
            stack = list(stack) if isinstance(stack, (list, tuple)) else []
            tok.meta['prefix_stack'] = [
                ("list", depth, marker_width)
            ] + stack
        tokens.extend(sub)

    def _reset_list_context_if_needed(self, stripped: str) -> None:
        """非列表项行出现时结束列表上下文（清缩进跟踪，防跨块误缩进）。"""
        if not stripped:
            return
        if (self._bq_active and stripped[0] == '>'
                and _is_blockquote_line(stripped)):
            # 引用块内的行不改变列表上下文（引用递归会剥离前缀后重新判定）
            return
        if _is_list_item_start(stripped):
            return
        self._clear_list_context()

    def _clear_list_context(self) -> None:
        """结束列表上下文（缩进栈 + 最近列表项元信息）。"""
        self._list_indents.clear()
        self._last_list_indent = -1
        self._last_list_content_col = -1
        # 自动编号列表（``#.``）随列表上下文结束清空（各级缩进重新从 1 开始）
        self._auto_numbers.clear()

    def _maybe_end_list_context(self, line: str, stripped: str) -> None:
        """空行后决定列表上下文是否延续（CommonMark 列表可含空行/多段）。

        修复前每个空行都无条件 ``_list_indents.clear()``——``- a\\n\\n  - b``
        的缩进子列被当作顶层（``• b`` 而非 ``  ◦ b``），``- a\\n\\n    - b``
        甚至退化为缩进代码块。现改为**延迟判定**：空行保留列表状态，下一个
        非空行再决定——

          - 缩进行（≥1 列）→ 列表项内续段 / 嵌套块，保留（列表内容列 + 4
            以上的普通文本按既有契约回到顶层缩进代码）；
          - 列表项起始行 → 保留（同级或嵌套由 ``_update_list_indent`` 处理）；
          - 懒续行（上一 token 是 LIST_ITEM 且本行非块起始）→ 保留；
          - 顶层引用块行 → 结束（引用内列表上下文独立）；
          - 其余顶层新块 / 段落 → 结束列表上下文。
        """
        if not self._list_indents or not stripped:
            return
        # ★ 列表项内块级容器收集期间不在此结束列表上下文：缩进回退的当前行
        #   需由 ``_handle_list_block_line`` 先**刷出已收集块**（它依赖
        #   ``_last_list_content_col`` 判定缩进）——修复前这里先清空上下文，
        #   刷出被跳过，容器内容延迟到文档结束才发射（与后续块顺序颠倒）。
        if self._list_block_active:
            return
        if self._bq_active and self._bq_in_recursion == 0:
            # ★ 引用块内仍在引用中的行（``_bq_active`` 为真）是同一引用的
            #   延续——列表上下文必须保留。修复前此处对每个引用行都调用
            #   ``_clear_list_context``：``> - a\\n>   ```js`` 的后续行进入
            #   ``_parse_normal_line`` 前列表上下文字段已被清空，列表项内的
            #   代码块/嵌套引用/子列表全部退化为顶层块（围栏丢失列表缩进、
            #   ``> > - a\\n> >   - b`` 子列表层级丢失）。引用**结束**时由
            #   ``_emit_blockquote_close`` 统一清理列表上下文。
            return
        indent = self._leading_indent_cols(line)
        if indent > 0:
            content_col = self._last_list_content_col
            # 列表项内容列 + 4 以上的**普通文本**行：按项目既有契约作为顶层
            # 缩进代码块渲染（``- a\\n\\n      code`` → ``` 代码块；列表项内
            # 缩进代码的既有语义由测试锁定）。列表项标记 / 块级容器（引用、
            # 围栏、表格…）仍归列表项内。
            if (content_col > 0 and indent >= content_col + 4
                    and not _is_list_item_start(stripped)
                    and not self._may_start_list_block(stripped)):
                # 仅清缩进栈，保留 ``_last_list_content_col``——缩进代码块的
                # 剥离量按「列表内容列 + 4」计算（既有契约），清掉会让代码
                # 内容多出列表内容列宽的前导空格。
                self._list_indents.clear()
            return
        if _is_list_item_start(stripped):
            return
        if (self._prev_emitted_type is TokenType.LIST_ITEM
                and not self._starts_new_block(stripped)):
            return
        self._clear_list_context()

    def _update_list_indent(self, indent: int):
        try:
            if not self._list_indents or indent > self._list_indents[-1]:
                self._list_indents.append(indent)
            elif indent < self._list_indents[-1]:
                while self._list_indents and indent < self._list_indents[-1]:
                    self._list_indents.pop()
                if not self._list_indents or indent != self._list_indents[-1]:
                    self._list_indents.append(indent)
        except Exception:
            _logger.debug("_update_list_indent异常", exc_info=True)

    # ── 段落 ─────────────────────────────────────────────

    @staticmethod
    def _starts_new_block(stripped: str) -> bool:
        """行是否开启一个新的块级元素（块引用懒续行 / 列表懒续行的终止判定）。

        只识别「行首即可确定」的块起始标记（标题 / 围栏 / 引用 / HTML 块 /
        列表项 / 分隔线 / 表格 / 容器块 / 定义类行）；普通文本（字母、数字
        后非列表标记等）返回 ``False``，可作为段落续行。

        判定**保守**：宁可判为「块起始」（关闭容器，走既有逻辑）也不把真正
        的新块误吞进引用/列表内容。
        """
        if not stripped:
            return True
        first = stripped[0]
        if first in ('#', '`', '~', '>', '<', '|'):
            return True
        if first in ('-', '*', '+'):
            if len(stripped) > 1 and stripped[1] == ' ':
                return True  # 无序列表项
            core = stripped.replace(' ', '')
            if len(core) >= 3 and _is_only_chars(core, first):
                return True  # 分隔线（``***`` / ``---`` / ``___``）
            if first == '+' and _is_grid_table_border(stripped):
                return True
            return False
        if first.isdigit():
            j = 1
            while j < len(stripped) and stripped[j].isdigit():
                j += 1
            if j < len(stripped) and stripped[j] in '.):' and (
                    j + 1 >= len(stripped) or stripped[j + 1] == ' '):
                return True  # 有序列表项
        if first == '(' and _parse_example_marker(stripped) is not None:
            return True  # Pandoc example list 项
        if first == '$' and stripped.startswith('$$'):
            return True
        if stripped == r'\[':
            return True
        if (stripped.startswith(':::') or stripped.startswith('!!!')
                or stripped.startswith('???')):
            return True
        if stripped.startswith('[^') or stripped.startswith('[//]:'):
            return True
        if stripped.startswith('*[') and ']:' in stripped:
            return True  # 缩写定义 ``*[ABBR]: ...``
        return False

    @staticmethod
    def _may_be_paragraph_text(first: str, stripped: str) -> bool:
        if first.isalpha():
            return True
        if first.isdigit():
            j = 1
            while j < len(stripped) and stripped[j].isdigit():
                j += 1
            # 支持 "1. " 和 "1) " 两种有序列表标记
            if j + 1 < len(stripped) and stripped[j] in ('.', ')') and stripped[j+1] == ' ':
                return False
            return True
        return False

    def _try_list_continuation(self, line: str, tokens: list[Token],
                               require_prev_list_item: bool = False) -> bool:
        """列表项续行判定：命中则产出续行 Token 并返回 True。

        条件（与渲染层 ``list_content_prefix`` 同源）：上一 Token 是
        ``LIST_ITEM``（实例级 ``_last_token_type``，跨 feed 保留）且本行缩进
        达到列表内容列 → 产出续行 Token（渲染为对齐列表内容的缩进行）；缩进
        不足时按 CommonMark 懒续行（上一行确为列表项行、且本行不是块起始）。

        Args:
            line: 原始行（含前导空白与行尾换行）。
            tokens: 输出 token 列表。
            require_prev_list_item: 是否要求「上一发射行是 LIST_ITEM」。段落
                fallback 路径传 True——该路径上的行可能是列表块**结束**后的
                独立缩进段落（空行打断列表），只凭 ``_last_token_type`` 会把
                它误吞为续行；快速通道保持原语义（列表项行一定紧跟在前）。

        ★ 修复（续行以行内格式开头时顺序错乱/标记泄漏）：续行判定此前只在
        「字母 / 中文开头的段落快速通道」内执行——续行以反引号 / 引号 / ``*``
        / ``[`` / ``<`` 等开头时（``  `code`…``、``  **粗体**…``、``  "引用"``）
        掉到段落 fallback，整行当普通段落：该段内容排到后续续行**之后**
        （顺序错乱）、列表内容缩进丢失、跨软换行的行内标记断裂（``**`` 泄漏
        到输出）。fallback 路径复用同一判定后与快速通道行为一致。
        """
        if not (self._last_token_type is TokenType.LIST_ITEM
                and self._last_list_indent >= 0):
            return False
        if require_prev_list_item and self._prev_emitted_type is not TokenType.LIST_ITEM:
            return False
        leading = 0
        for ch in line:
            if ch in ' \t':
                leading += 1
            else:
                break
        meta = {
            "continuation": True,
            "indent": self._last_list_indent,
            "depth": len(self._list_indents) or 1,
            "marker_width": self._last_list_marker_width,
        }
        if leading >= self._last_list_content_col:
            tokens.append(Token(TokenType.LIST_ITEM, line.rstrip('\n'), meta))
            return True
        # ★ 懒续行（CommonMark lazy continuation）：紧凑列表项的段落续行可
        #   省略（或不足）缩进——``- foo\nbar`` 中 ``bar`` 仍属列表项内容
        #   （渲染 ``• foo`` / ``  bar``）。仅当上一行确实是列表项行
        #   （``_prev_emitted_type``，空行/其它块会打断）且本行不是块起始时
        #   成立，避免把列表后的普通段落误吞进列表项。
        if (self._prev_emitted_type is TokenType.LIST_ITEM
                and not self._starts_new_block(_strip_left(line).rstrip('\n'))):
            meta["lazy"] = True
            tokens.append(Token(TokenType.LIST_ITEM, line.rstrip('\n'), meta))
            return True
        return False

    @staticmethod
    def _is_fn_continuation_line(line: str) -> bool:
        """脚注定义续段行（缩进 4 空格或 Tab，CommonMark 脚注续段规则）。"""
        return line[:4] == '    ' or line[:1] == '\t'

    def _handle_paragraph_line(self, line: str, tokens: list[Token]):
        self._pending_fn_def = None
        # 定义续段缓冲非空（定义列表的空行后缩进段落）→ 先作为独立缩进段落
        # 输出，避免被紧随其后的普通段落行清空而丢失内容。
        if self._def_cont_buffer:
            cont_text = '\n'.join(self._def_cont_buffer)
            self._def_cont_buffer.clear()
            tokens.append(Token(TokenType.DEFINITION_ITEM, cont_text,
                                {"term": "", "continuation": True}))
        raw = line.rstrip('\n')
        # ★ Pandoc simple table：表头行需要保留原始行首缩进（列边界由分隔行
        #   的 ``-`` 段位置决定；去掉 ≤3 空格会让表头整体左移、单元格错位）。
        raw_for_table = raw
        # ★ CommonMark：段落行的行首 **≤3 个空格**缩进被忽略（「Up to three
        #   spaces of leading spaces are allowed and ignored」）；4+ 空格属缩进
        #   代码块、由上游分支判定，段落内的 4 空格续行保守保留原样。修复前
        #   原样保留行首空格 → 模型输出的缩进段落整段右移（渲染出行首缩进）。
        if raw[:1] == ' ':
            _sp = 0
            while _sp < len(raw) and raw[_sp] == ' ':
                _sp += 1
            if 0 < _sp <= 3:
                raw = raw[_sp:]
        # ★ 行内代码跨行状态：维护当前段落内未闭合的反引号 run 长度——
        #   CommonMark 代码段内的行尾**不**构成硬换行（`` `foo  `` + 换行 +
        #   `` bar` `` 的双空格是代码内容）；修复前无条件把行尾双空格替换为
        #   ``<br>``，跨行行内代码被污染（渲染出字面 ``<br>``）。
        if not self._pending_lines:
            self._para_code_ticks = 0
        _ticks = self._para_code_ticks
        _i = 0
        _row = raw
        while _i < len(_row):
            if _row[_i] == '`':
                _j = _i
                while _j < len(_row) and _row[_j] == '`':
                    _j += 1
                _run = _j - _i
                if _ticks == 0:
                    _ticks = _run
                elif _run == _ticks:
                    _ticks = 0
                _i = _j
            else:
                _i += 1
        self._para_code_ticks = _ticks
        _trailing_in_code = _ticks != 0
        # ★ 尾随双空格 → 硬换行 (<br>)
        if not _trailing_in_code and len(raw) >= 2 and raw[-1] == ' ' and raw[-2] == ' ':
            raw = raw[:-2] + '<br>'
        # ★ 尾随反斜杠 → 硬换行（CommonMark 反斜杠换行语法）
        # 反斜杠换行：行末 \ 变成 <br>，但 \\ 是转义的反斜杠保持为 \
        elif not _trailing_in_code and len(raw) >= 1 and raw[-1] == '\\':
            backslash_count = 0
            i = len(raw) - 1
            while i >= 0 and raw[i] == '\\':
                backslash_count += 1
                i -= 1
            if backslash_count % 2 == 1:
                # 奇数个反斜杠：最后一个 \ 消耗为硬换行标记
                raw = raw[:-(backslash_count)] + '\\' * (backslash_count // 2) + '<br>'
        self._pending_lines.append(raw)
        self._pending_raw_lines.append(raw_for_table)

    def _flush_paragraph(self, tokens: list[Token]):
        """刷新段落到 Token。如果存在待刷的定义续行内容，先合并追加。

        ★ 引用块内（``_bq_active``）的段落以 ``BLOCKQUOTE_LINE`` 发出（携带
        当前嵌套深度）——修复前统一以 ``PARAGRAPH`` 发出：凡是先 ``_flush_paragraph``
        再 ``_emit_blockquote_close`` 的路径（空行/标题/列表/fence 起始）都会
        让引用内容以无前缀的普通段落上屏，且关闭时缓冲已空 → 额外输出一个
        空边框行。与历史实现 ``InlineHandler``（BLOCKQUOTE_LINE 立即带
        深度前缀渲染）语义对齐。
        """
        if self._pending_table_caption is not None and self._pending_lines:
            # 前置表注后跟的是普通段落（而非表格）：表注按段落首行输出。
            self._pending_lines.insert(0, self._pending_table_caption)
            self._pending_table_caption = None
        if self._def_cont_buffer:
            cont_text = '\n'.join(self._def_cont_buffer)
            if self._pending_lines:
                self._pending_lines[-1] = self._pending_lines[-1] + '\n' + cont_text
            else:
                # 空行后的定义续段：作为独立缩进段落（对齐定义内容列），
                # 而非顶格普通段落——修复前 `术语\n: 定义\n\n    续段` 的续段
                # 顶格输出、与定义无缩进关系。
                tokens.append(Token(TokenType.DEFINITION_ITEM, cont_text,
                                    {"term": "", "continuation": True}))
            self._def_cont_buffer.clear()
        if self._pending_lines:
            content = '\n'.join(self._pending_lines)
            self._pending_lines = []
            self._pending_raw_lines = []
            attrs = self._pending_para_attrs
            self._pending_para_attrs = None
            meta = {"attrs": attrs} if attrs else {}
            if self._bq_active:
                depth = self._bq_depth_stack[-1] if self._bq_depth_stack else 1
                meta["depth"] = depth
                tokens.append(Token(TokenType.BLOCKQUOTE_LINE, content, meta))
            else:
                tokens.append(Token(TokenType.PARAGRAPH, content, meta))

    # ── 空行 ─────────────────────────────────────────────

    def _handle_empty_line(self, tokens: list[Token]):
        if self._list_block_active:
            # 列表项内块级容器的块内空行：并入收集缓冲（不产出 EMPTY_LINE，
            # 也保留列表上下文，使 ``- 项`` 空行后的围栏代码块仍归入该项）。
            self._list_block_lines.append('')
            return
        # 前置表注与表格之间允许空行：表注待定且当前无段落内容时不产生空行，
        # 避免表格上方出现多余空行（表注稍后随表格发射）。
        if self._pending_table_caption is not None and not self._pending_lines:
            return
        # 脚注定义 / 定义列表续行待定状态跨空行保留（GFM 多段落：空行后缩进
        # 续段仍归入同一脚注 / 定义）；无待定状态时无需处理。
        # 注意：此处**不清空** ``_def_cont_buffer``——定义续段交由紧随的
        # ``_flush_paragraph`` 输出（清空会导致续段内容丢失）。
        if self._pending_fn_def is not None:
            self._pending_fn_blank = True
        if self._in_admonition:
            self._emit_admonition_close_ref(tokens)
        self._flush_paragraph(tokens)
        self._emit_blockquote_close(tokens)
        # ★ 列表跨空行延续：空行**不**清空列表缩进栈——列表项可含多段/空行
        #   （``- 项\n\n  续段`` / ``- 项\n\n  - 子项``）。列表是否结束由下一个
        #   非空行经 ``_maybe_end_list_context`` 判定（修复前无条件 clear，
        #   空行后的嵌套列表层级丢失、4 空格子列表退化为缩进代码块）。
        # 空行打断「参考式链接定义 + 下一行标题」的关联（标题须紧跟定义行）；
        # 未补全的 ``[id]:``（URL 待定）按段落输出，不静默丢弃。
        self._pending_ref_title = None
        self._pending_ref_def = None
        if self._pending_ref_def_text:
            self._pending_lines.append(self._pending_ref_def_text)
            self._pending_ref_def_text = ""
        if self._table_pending_rows:
            self._emit_pending_table(tokens)
        if self._state == _State.TABLE_ACTIVE:
            self._emit_table(tokens)
        tokens.append(Token(TokenType.EMPTY_LINE))

    # ── 显示数学块 ──────────────────────────────────────

    def _start_display_math(self, tokens: list[Token]):
        self._state = _State.DISPLAY_MATH_BLOCK
        self._block_lines = []
        self._math_env_end = None
        tokens.append(Token(TokenType.MATH_BLOCK_OPEN))

    def _start_math_block(self, tokens: list[Token]):
        self._state = _State.MATH_BLOCK
        self._block_lines = []
        self._math_env_end = None
        tokens.append(Token(TokenType.MATH_BLOCK_OPEN))

    def _start_math_env(self, env: str, begin_line: str, tokens: list[Token]):
        """KaTeX auto-render 显示环境（``\\begin{align}`` 无 ``$$`` 定界符）。

        进入 MATH_BLOCK 状态并以 ``\\end{env}`` 作为结束标记；源码保留
        ``\\begin`` / ``\\end`` 行（公式渲染器按环境语义排版）。
        """
        self._state = _State.MATH_BLOCK
        self._block_lines = [begin_line]
        self._math_env_end = "\\end{" + env + "}"
        tokens.append(Token(TokenType.MATH_BLOCK_OPEN))

    def _emit_math_block(self, tokens: list[Token]):
        source = '\n'.join(self._block_lines)
        tokens.append(Token(TokenType.MATH_BLOCK_CLOSE, source,
                            {"source": source}))
        self._math_env_end = None
        self._state = _State.NORMAL

    # ── Mermaid ──────────────────────────────────────────

    def _emit_mermaid_block(self, tokens: list[Token]):
        source = ''.join(self._block_lines).strip()
        # ★ 修复（Mermaid 内容丢失）：``source`` 必须同时写入 ``meta["source"]``
        #   ——渲染引擎只读 ``meta["source"]``（``MERMAID_BLOCK_CLOSE`` 分支），
        #   仅放 content 时 ``src`` 取到引擎的空缓冲 → Mermaid 块提交后只剩空框。
        tokens.append(Token(TokenType.MERMAID_BLOCK_CLOSE, source,
                            {"source": source}))
        self._state = _State.NORMAL

    # ── Details ─────────────────────────────────────────

    def _try_details_open(self, stripped: str) -> bool:
        try:
            lower = stripped.lower()
            return lower.startswith('<details')
        except Exception:
            _logger.debug("_try_details_open异常，返回False", exc_info=True)
            return False

    def _start_details(self, stripped: str, tokens: list[Token]):
        self._state = _State.DETAILS_BLOCK
        self._details_depth = 1
        self._details_summary = ''
        self._details_open_emitted = False
        # ``<details open>``：HTML 布尔属性（存在即为真）——渲染层显示展开图标
        try:
            _tag, attrs = parse_open_tag(stripped)
            self._details_open = "open" in attrs
        except Exception:
            self._details_open = False
        self._block_lines = []
        lower = stripped.lower()
        # 同行 ``</details>``（单行折叠块）：截断标签后的内容，避免正文
        # 夹带字面 ``</details>``（修复前只对含 <summary> 的行做了部分处理，
        # 且 ``find(..., sm_start)`` 在无 summary 时从末尾搜索 → 找不到闭合，
        # 状态残留把后续行全部吞进折叠块）。
        close_pos = lower.find('</details>')
        text = stripped[:close_pos] if close_pos >= 0 else stripped
        sm_start = lower.find('<summary')
        if sm_start >= 0:
            self._handle_details_summary_line(text, tokens)
        else:
            tag_end = text.find('>')
            body = text[tag_end + 1:].strip() if tag_end >= 0 else ''
            if body:
                self._block_lines.append(body)
        if close_pos >= 0:
            self._emit_details_close(tokens)
            # ★ 同行闭合标签之后的剩余文本（``<details>…</details> 后文``）
            #   回灌 NORMAL——修复前整行只用于折叠块，其后文本丢弃。
            rest = stripped[close_pos + len('</details>'):]
            if rest.strip():
                self._emit_html_rest(rest, tokens)

    # ── HTML 块 ──────────────────────────────────────────

    @staticmethod
    def _is_stray_html_close(line: str) -> bool:
        """整行是否为**孤立的 HTML 闭合标签**（``</div>`` / ``</table>``）。

        闭合标签没有对应的开块（NORMAL 状态下遇到）时不能开启 HTML 块——修复
        前 ``</div>`` 被 ``_try_block_html`` 当作块起始，后续文档全部被吞进伪
        HTML 块（显示一个 ``▸ <div 区块>`` 头行 + 其余内容缩进错位）。此类行
        本身没有可见语义，调用方应静默消费。
        """
        s = (line or "").strip()
        if len(s) < 4 or not s.startswith("</") or not s.endswith(">"):
            return False
        inner = s[2:-1].strip()
        if not inner:
            return False
        tag = inner.split(None, 1)[0]
        if not tag:
            return False
        for ch in tag:
            if not (ch.isalnum() or ch in "-:_"):
                return False
        return True

    def _emit_html_rest(self, rest: str, tokens: list[Token]) -> None:
        """HTML 块闭合标签**之后**的剩余文本 → 回灌 NORMAL 解析。

        HTML 行允许块内联文本：``<div>a</div> 后续段落``、``<p>a</p><p>b</p>``、
        ``</ol> 后文``。修复前这些「闭合标签之后的文本」被整行丢弃（内容
        静默丢失）。此处去掉可能的多余闭合标签后交回普通行解析，保证内容与
        后续 Markdown 结构（段落/列表/新 HTML 块）不被吞。

        多余闭合标签（``</div></div>``）本身无可见语义，逐个剥除；剥除后仍有
        文本才回灌，避免空行/孤立闭合标签进入段落。
        """
        text = (rest or "").strip()
        while text.startswith("</"):
            gt = text.find(">")
            if gt < 0:
                return
            text = text[gt + 1:].lstrip()
        if text:
            self._parse_normal_line(text + "\n", tokens)

    def _try_block_html(self, stripped: str) -> str | None:
        lower = stripped.lower()
        i = 0
        while i < len(lower) and lower[i] in ' \t':
            i += 1
        if i >= len(lower) or lower[i] != '<':
            return None
        i += 1
        if i < len(lower) and lower[i] == '/':
            i += 1
        tag_start = i
        while i < len(lower) and (lower[i].isalnum() or lower[i] in '-:'):
            i += 1
        tag = lower[tag_start:i]
        if tag and (tag in _BLOCK_HTML_TAGS or tag in _VOID_HTML_TAGS):
            return tag
        return None

    def _is_html_close(self, stripped: str, tag: str) -> bool:
        lower = stripped.lower().strip()
        return lower == f'</{tag}>' or lower.startswith(f'</{tag} ')

    def _start_html_block(self, tag: str, tokens: list[Token],
                           line_content: str = ""):
        self._state = _State.HTML_BLOCK
        self._block_html_tag = tag
        self._html_lines = []
        self._html_depth = 1
        # 开标签属性（``align`` / ``class`` / ``value``…）：渲染层据此做
        # 居中 / 语言推断 / 进度条等语义化呈现（``_html_attrs`` 单一真源）。
        _open_tag, html_attrs = parse_open_tag(line_content)
        # 结构化收集阶段（``<ol start>`` 等）也要用到开标签属性
        self._html_block_attrs = html_attrs
        heading_level = _HTML_HEADING_LEVELS.get(tag)
        if tag in _VOID_HTML_TAGS and tag not in ('hr',):
            # 空元素单行（``<img>`` / ``<input>`` / ``<source>`` / ``<track>``…）：
            # 立即 OPEN+CLOSE（不进入 HTML_BLOCK 状态——空元素没有结束标签，
            # 否则会把后续文档全部吞进本块）。标签后的剩余文本作为段落 Token
            # 发射，保证内容不丢（``<img …> 说明``）。
            tokens.append(Token(TokenType.HTML_BLOCK_OPEN, "",
                                {"tag": tag, "attrs": html_attrs,
                                 "tail": _after_open_tag_text(line_content)}))
            tokens.append(Token(TokenType.HTML_BLOCK_CLOSE, "", {"tag": tag}))
            self._state = _State.NORMAL
            return
        if heading_level is not None:
            # ``<h1>``~``<h6>``：内容按 Markdown 标题语义渲染（不显示标签行）
            self._start_html_heading(tokens, line_content, heading_level)
            return
        if tag == 'p':
            # ``<p>`` 块：内容按普通段落渲染（不显示 ``▸ <p>`` 标记行）
            self._start_html_paragraph(tokens, line_content)
            return
        if tag == 'pre':
            # ``<pre>`` 块：内容按代码块渲染
            self._start_html_pre(tokens, line_content)
            return
        if tag == 'blockquote':
            # ``<blockquote>`` 块：内容按引用行渲染（``│`` 前缀）
            self._start_html_blockquote(tokens, line_content)
            return
        tokens.append(Token(TokenType.HTML_BLOCK_OPEN, "",
                            {"tag": tag, "attrs": html_attrs}))
        if not line_content:
            return
        line_text = line_content.rstrip('\n')
        close_tag = f'</{tag}>'
        lower_line = line_content.lower()
        if tag in self._HTML_COLLECT_TAGS:
            # 结构化标签（``<table>``/``<ul>``/``<ol>``）：起始行纳入原始行流
            # （嵌套列表的层数依赖起始 ``<ul>``/``<ol>`` 入栈），整块收集后
            # 尝试解析为结构化 Token，失败则逐行回退（内容不丢）。
            self._html_lines.append(line_text)
            # ★ 起始行标签后的说明文本（``<table>表格说明`` / ``<ul>列表``）：
            #   不属于结构数据，以内容行立即输出——修复前被结构化解析静默丢弃
            #   （整行只参与 ``<tr>``/``<li>`` 提取，标签外文本消失）。含结构
            #   标签（``<ul><li>a</li>``）时交给结构化解析，避免重复显示。
            tail_text = _after_open_tag_text(line_content)
            if tail_text and '<' not in tail_text:
                tokens.append(Token(TokenType.HTML_BLOCK_LINE, tail_text,
                                    {"tag": tag}))
            if close_tag in lower_line:
                if self._emit_html_structured(tokens):
                    self._state = _State.NORMAL
                    # ★ 闭合标签之后的剩余文本（``<ul>…</ul> 后文``）回灌
                    #   NORMAL——修复前整行被结构化解析消费，后文丢失。
                    _before, rest = _html_close_split(line_text, tag)
                    self._emit_html_rest(rest, tokens)
                    return
                for raw in self._html_lines:
                    tokens.append(Token(TokenType.HTML_BLOCK_LINE, raw,
                                        {"tag": tag}))
                self._html_lines = []
                tokens.append(Token(TokenType.HTML_BLOCK_CLOSE, "",
                                    {"tag": tag}))
                self._state = _State.NORMAL
            return
        if close_tag in lower_line:
            tag_end = -1
            search_start = lower_line.find(tag)
            if search_start >= 0:
                tag_end = line_content.find('>', search_start + len(tag))
            if tag_end >= 0:
                inner = line_content[tag_end + 1:]
                close_pos = inner.lower().find(close_tag)
                if close_pos >= 0:
                    content = inner[:close_pos].strip()
                    if content:
                        tokens.append(Token(TokenType.HTML_BLOCK_LINE,
                                            content, {"tag": tag}))
                    tokens.append(Token(TokenType.HTML_BLOCK_CLOSE, "",
                                        {"tag": tag}))
                    self._state = _State.NORMAL
                    # ★ 单行闭合后的剩余文本（``<div>a</div> 后文`` /
                    #   ``<div>a</div><div>b</div>``）回灌——修复前只取首个
                    #   闭合标签之前的内容，其后文本整段丢失。
                    self._emit_html_rest(inner[close_pos + len(close_tag):],
                                         tokens)
                    return
        # ★ 开标签同行文本（多行块，如 ``<div>开头\n中间\n结束</div>``）：作为
        #   内容行输出——修复前 ``_start_html_block`` 只把整行用于结构化收集，
        #   非结构化标签的同行文本被静默丢弃（``<div>`` 块内容整块消失）。
        tail_text = _after_open_tag_text(line_content)
        if tail_text:
            tokens.append(Token(TokenType.HTML_BLOCK_LINE, tail_text,
                                {"tag": tag}))

    #: 需要收集原始行整体解析的 HTML 块标签（``<table>`` → 框线表格；
    #: ``<ul>``/``<ol>`` → 嵌套列表项；``<dl>`` → 定义列表）
    _HTML_COLLECT_TAGS: frozenset = frozenset({'table', 'ul', 'ol', 'dl'})

    def _feed_html_paragraph_line(self, stripped: str,
                                  tokens: list[Token]) -> None:
        """``<p>`` HTML 块内行 → PARAGRAPH（闭合行只取其前的文本）。

        闭合标签之后的文本回灌 NORMAL（``<p>a</p> 后文`` / 闭合行同行的
        ``<p>b</p>`` 不再随闭合标签丢失）。
        """
        text = stripped
        rest = ""
        if self._html_depth <= 0:
            self._state = _State.NORMAL
            text, rest = _html_close_split(text, 'p')
        if text.strip():
            tokens.append(Token(TokenType.PARAGRAPH, text.strip()))
        if rest:
            self._emit_html_rest(rest, tokens)

    def _start_html_heading(self, tokens: list[Token],
                            line_content: str, level: int) -> None:
        """``<h1>``~``<h6>`` HTML 标题块 → HEADING Token（按级别样式）。"""
        text = (line_content or "").strip()
        if not text:
            return
        low = text.lower()
        close_tag = f'</h{level}>'
        if low.startswith(f'<h{level}'):
            gt = text.find('>')
            inner = text[gt + 1:] if gt >= 0 else ''
            close = inner.lower().find(close_tag)
            if close >= 0:
                self._state = _State.NORMAL
                content = inner[:close].strip()
                if content:
                    tokens.append(Token(TokenType.HEADING, content,
                                        {"level": level}))
                # ★ 闭合标签后的剩余文本（``<h2>标题</h2> 后文``）回灌。
                self._emit_html_rest(inner[close + len(close_tag):], tokens)
                return
            content = inner.strip()
            if content:
                tokens.append(Token(TokenType.HEADING, content,
                                    {"level": level}))
            return
        if low.startswith(f'</h{level}'):
            self._state = _State.NORMAL
            gt = text.find('>')
            self._emit_html_rest(text[gt + 1:] if gt >= 0 else '', tokens)
            return
        tokens.append(Token(TokenType.HEADING, text, {"level": level}))

    def _feed_html_heading_line(self, stripped: str, tokens: list[Token],
                                level: int) -> None:
        """``<h1>``~``<h6>`` 块内行 → HEADING（闭合行只取其前文本）。

        闭合标签之后的文本回灌 NORMAL（``<h2>标题</h2> 后文`` 不再丢失）。
        """
        text = stripped
        rest = ""
        if self._html_depth <= 0:
            self._state = _State.NORMAL
            text, rest = _html_close_split(text, f'h{level}')
        if text.strip():
            tokens.append(Token(TokenType.HEADING, text.strip(),
                                {"level": level}))
        if rest:
            self._emit_html_rest(rest, tokens)

    def _start_html_pre(self, tokens: list[Token],
                        line_content: str) -> None:
        """``<pre>`` HTML 预格式化块 → 代码块（语言由 ``class`` 推断）。"""
        text = (line_content or "").strip()
        if not text:
            return
        low = text.lower()
        if low.startswith('<pre'):
            # 语言推断：``<pre class="language-python">`` 或内层
            # ``<code class="language-python">``（无则回退 ``text``）。
            self._html_pre_lang = _html_pre_language(text)
            gt = text.find('>')
            inner = text[gt + 1:] if gt >= 0 else ''
            close = inner.lower().find('</pre>')
            if close >= 0:
                self._state = _State.NORMAL
                self._emit_html_pre_lines([inner[:close]], tokens)
                # ★ 闭合标签后的剩余文本（``<pre>代码</pre> 后文``）回灌。
                self._emit_html_rest(inner[close + len('</pre>'):], tokens)
                return
            self._html_lines.append(inner)
            return
        self._html_lines.append(text)

    def _feed_html_pre_line(self, raw_line: str, tokens: list[Token]) -> None:
        """``<pre>`` 块内行 → 代码行缓冲（保留原始缩进；闭合时整块输出）。"""
        line = raw_line.rstrip('\n')
        if self._html_depth <= 0:
            self._state = _State.NORMAL
            before, rest = _html_close_split(line, 'pre')
            if before:
                self._html_lines.append(before)
            self._emit_html_pre_lines(self._html_lines, tokens)
            self._html_lines = []
            # ★ 闭合标签后的剩余文本（``</pre> 后文``）回灌，不再随块关闭丢弃。
            if rest:
                self._emit_html_rest(rest, tokens)
            return
        self._html_lines.append(line)

    def _emit_html_pre_lines(self, lines: list[str], tokens: list[Token]) -> None:
        content = "\n".join(lines).strip('\n')
        if not content.strip():
            return
        lang = getattr(self, "_html_pre_lang", "") or _html_pre_language(content)
        # ``<pre><code class="...">…</code></pre>``：剥离内层 ``<code>`` 标签
        # （语言已从 class 提取），避免标签字面混入代码内容。
        # ★ 逐行剥离：仅由 ``<code>`` / ``</code>`` 构成的闭合标签行剥离后为
        #   空行——不得作为代码内容保留（修复前 ``</code>`` 行在代码块内渲染
        #   出一个多余空行）。
        kept: list[str] = []
        for raw_line in content.split("\n"):
            low_line = raw_line.lower()
            cleaned = _strip_inline_code_tags(raw_line)
            if (not cleaned.strip()
                    and ("<code" in low_line or "</code>" in low_line)):
                continue
            kept.append(cleaned)
        content = "\n".join(kept)
        # HTML 语义：``<pre>`` 内容中的实体解码（``&lt;`` → ``<``）
        content = decode_html_entities(content)
        if not content.strip():
            return
        tokens.append(Token(TokenType.CODE_BLOCK, content,
                            {"lang": lang or "text", "closed": True}))

    def _start_html_blockquote(self, tokens: list[Token],
                               line_content: str) -> None:
        """``<blockquote>`` HTML 引用块 → 引用行（``│`` 前缀渲染）。"""
        text = (line_content or "").strip()
        if not text:
            return
        low = text.lower()
        if low.startswith('<blockquote'):
            gt = text.find('>')
            inner = text[gt + 1:] if gt >= 0 else ''
            close = inner.lower().find('</blockquote>')
            if close >= 0:
                self._state = _State.NORMAL
                content = inner[:close].strip()
                if content:
                    tokens.append(Token(TokenType.BLOCKQUOTE_LINE, content,
                                        {"depth": 1}))
                # ★ 闭合标签后的剩余文本（``</blockquote> 后文``）回灌。
                self._emit_html_rest(
                    inner[close + len('</blockquote>'):], tokens)
                return
            if inner.strip():
                tokens.append(Token(TokenType.BLOCKQUOTE_LINE, inner.strip(),
                                    {"depth": 1}))
            return
        if low.startswith('</blockquote'):
            self._state = _State.NORMAL
            # 孤立闭合行之后的文本同属普通内容，不得随闭合标签丢弃。
            gt = text.find('>')
            self._emit_html_rest(text[gt + 1:] if gt >= 0 else '', tokens)
            return
        tokens.append(Token(TokenType.BLOCKQUOTE_LINE, text, {"depth": 1}))

    def _feed_html_blockquote_line(self, stripped: str,
                                   tokens: list[Token]) -> None:
        """``<blockquote>`` 块内行 → 引用行（闭合行只取其前文本）。

        闭合标签之后的文本回灌 NORMAL（``</blockquote> 后文`` 不再丢失）。
        """
        if self._html_depth <= 0:
            self._state = _State.NORMAL
            before, rest = _html_close_split(stripped, 'blockquote')
            text = before.strip()
            if text:
                tokens.append(Token(TokenType.BLOCKQUOTE_LINE, text,
                                    {"depth": 1}))
            if rest:
                self._emit_html_rest(rest, tokens)
            return
        if stripped.strip():
            tokens.append(Token(TokenType.BLOCKQUOTE_LINE, stripped.strip(),
                                {"depth": 1}))

    def _start_html_paragraph(self, tokens: list[Token],
                              line_content: str) -> None:
        """``<p>`` HTML 段落块：内容作为普通段落 Token（不显示标签标记）。

        支持单行 ``<p>x</p>`` 与多行 ``<p>\\nx\\n</p>``（每行一个段落 Token，
        行内 Markdown 由段落渲染器解析）。
        """
        text = (line_content or "").strip()
        self._html_depth = 1
        if not text:
            return
        lower = text.lower()
        if lower.startswith('<p'):
            gt = text.find('>')
            inner = text[gt + 1:] if gt >= 0 else ''
            close = inner.lower().find('</p>')
            if close >= 0:
                content = inner[:close].strip()
                if content:
                    tokens.append(Token(TokenType.PARAGRAPH, content))
                self._state = _State.NORMAL
                # ★ 闭合标签后的剩余文本（``<p>a</p><p>b</p>`` / ``…</p> 后文``）
                #   回灌——修复前整段丢弃。
                self._emit_html_rest(inner[close + len('</p>'):], tokens)
                return
            content = inner.strip()
            if content:
                tokens.append(Token(TokenType.PARAGRAPH, content))
            return
        if lower.startswith('</p'):
            self._state = _State.NORMAL
            # 孤立闭合行之后的文本同属普通内容，不得随闭合标签丢弃。
            gt = text.find('>')
            self._emit_html_rest(text[gt + 1:] if gt >= 0 else '', tokens)
            return
        tokens.append(Token(TokenType.PARAGRAPH, text))

    def _collect_html_line(self, line: str) -> bool:
        """结构化 HTML 块（``<table>`` / ``<ul>`` / ``<ol>``）的行收集。"""
        if self._block_html_tag not in self._HTML_COLLECT_TAGS:
            return False
        self._html_lines.append(line.rstrip('\n'))
        return True

    def _emit_html_structured(self, tokens: list[Token]) -> bool:
        """结构化 HTML 块（表格 / 列表 / 定义列表）→ 结构化 Token（成功返回 True）。"""
        if self._block_html_tag == 'table':
            return self._emit_html_table(tokens)
        if self._block_html_tag in ('ul', 'ol'):
            return self._emit_html_list(tokens)
        if self._block_html_tag == 'dl':
            return self._emit_html_dl(tokens)
        return False

    def _emit_html_dl(self, tokens: list[Token]) -> bool:
        """把收集的 ``<dl>`` 行解析为 DEFINITION_ITEM Token（术语 + 定义）。

        同一术语的多个 ``<dd>`` 共享术语（首个定义携带 ``term``，其余按续行
        缩进渲染，与 Markdown 定义列表语义一致）。
        """
        lines = self._html_lines
        self._html_lines = []
        items = _parse_html_dl_items("\n".join(lines))
        emitted = False
        current_term = ""
        for kind, text in items:
            if kind == 'dt':
                if current_term:
                    # 上一个术语没有任何定义 → 单独输出术语行（不丢内容）
                    tokens.append(Token(TokenType.DEFINITION_ITEM, "",
                                        {"term": current_term}))
                    emitted = True
                current_term = text
                continue
            if not text:
                continue
            tokens.append(Token(TokenType.DEFINITION_ITEM, text,
                                {"term": current_term}))
            current_term = ""
            emitted = True
        if current_term:
            tokens.append(Token(TokenType.DEFINITION_ITEM, "",
                                {"term": current_term}))
            emitted = True
        return emitted

    def _emit_html_list(self, tokens: list[Token]) -> bool:
        """把收集的 ``<ul>`` / ``<ol>`` 行解析为带嵌套深度的 LIST_ITEM Token。

        ``<ol start="3">`` 与 ``<li value="5">`` 的显式编号生效（无则从 1 开始）。
        """
        lines = self._html_lines
        self._html_lines = []
        start = None
        if self._block_html_tag == 'ol':
            raw_start = (getattr(self, "_html_block_attrs", None) or {}).get("start")
            if raw_start:
                try:
                    start = int(str(raw_start).strip())
                except ValueError:
                    start = None
        items = _parse_html_list_items("\n".join(lines), self._block_html_tag,
                                       start=start)
        emitted = False
        for depth, ordered, number, text in items:
            if not text:
                continue
            tokens.append(Token(TokenType.LIST_ITEM, text, {
                "indent": (depth - 1) * 2,
                "depth": depth,
                "bullet": not ordered,
                "number": number,
            }))
            emitted = True
        return emitted

    def _emit_html_table(self, tokens: list[Token]) -> bool:
        """把收集的 ``<table>`` HTML 行解析为 TABLE token（成功返回 True）。

        列对齐由 ``<td align=...>`` / ``style="text-align:..."`` 推断（显式对齐
        优先，缺省左对齐）；``<caption>`` 转为表注 Token。
        """
        if self._block_html_tag not in self._HTML_COLLECT_TAGS:
            return False
        lines = self._html_lines
        self._html_lines = []
        rows: list[list[str]] = []
        row_attr_list: list[list[str]] = []
        row_aligns: list[list[str]] = []
        caption: str | None = None
        for raw in lines:
            cap = _extract_html_tag_text(raw, 'caption')
            if cap is not None:
                caption = cap
                # ★ 不在取到 caption 后 continue：单行 ``<table><caption>…</caption>
                #   <tr>…</tr></table>`` 的 caption 与行数据在同一行，跳过会
                #   导致该行所有 ``<tr>`` 丢失（表格内容全空，只剩标签头行）。
            for tr in _iter_html_tag_blocks(raw, 'tr'):
                cells_attrs = list(_iter_html_cells(tr))
                if cells_attrs:
                    rows.append([text for text, _attrs in cells_attrs])
                    row_attr_list.append([attrs for _text, attrs in cells_attrs])
                    row_aligns.append(_extract_html_cell_aligns(tr))
        if not rows:
            return False
        # ★ 列数按 colspan 展开后的最大行宽自适应，且**不丢弃**任何数据行——
        #   修复前以第一行单元格数为列数、``len(r) > ncols`` 的行被整行丢弃
        #   （``<th colspan="2">`` 表头 + 两列数据行的常见形态数据全丢）。
        norm, ncols = _layout_html_table_rows(rows, row_attr_list)
        if not norm or ncols == 0:
            return False
        alignments = ['left'] * ncols
        for aligns in row_aligns:
            for i, align in enumerate(aligns[:ncols]):
                if align and alignments[i] == 'left':
                    alignments[i] = align
        tokens.append(Token(TokenType.TABLE, "", {
            "rows": norm, "alignments": alignments,
        }))
        if caption:
            tokens.append(Token(TokenType.TABLE_CAPTION, caption))
        self._emit_table_caption(tokens)
        return True

    # ── Fenced Div ───────────────────────────────────────

    def _handle_fenced_div_open(self, stripped: str, tokens: list[Token]):
        # ★ Pandoc：开启栅栏为 3 个及以上冒号；闭合栅栏须**不短于**开启
        #   栅栏。修复前固定按 3 个冒号切分——``:::: note`` 的类型被解析成
        #   ``:``、``::::`` 无法闭合外层容器（内层 ``:::`` 反被当成外层闭合，
        #   嵌套容器结构错乱）。
        fence_len = len(stripped) - len(stripped.lstrip(':'))
        if fence_len < 3:
            fence_len = 3
        rest = stripped[fence_len:].lstrip()
        div_type = ''
        text = ''
        div_attrs: dict = {}
        if rest:
            handled = False
            if rest.startswith('{'):
                # ★ Pandoc 属性语法 ``::: {.warning #id key=val}``：首个类名作为
                #   容器类型（与 ``::: warning`` 同语义）；属性块之后若有文本
                #   则作为标题。修复前整个 ``{.warning}`` 被当作类型名，渲染为
                #   ``▪ {.WARNING}``。属性块**有效**时不再把属性原文当类型
                #   （无类名 → 回落默认类型）；无效（如 ``{color:red}``）时回退
                #   既有行为（整串作为类型），不吞内容。
                from ._pandoc_attrs import parse_braced_attrs, pandoc_type_from_attrs
                attrs, used = parse_braced_attrs(rest)
                if attrs is not None:
                    div_attrs = attrs
                    div_type = pandoc_type_from_attrs(attrs)
                    text = rest[used:].strip()
                    handled = True
            if not handled:
                space = rest.find(' ')
                if space > 0:
                    div_type = rest[:space]
                    text = rest[space + 1:].strip()
                else:
                    div_type = rest
        if not div_type:
            div_type = 'NOTE'
        self._block_div_type = div_type.upper()
        self._block_div_attrs = div_attrs
        if not text and div_attrs:
            # 属性形式 ``::: {.note title="T"}`` 的标题
            text = str((div_attrs.get("attrs") or {}).get("title", "") or "")
        # ★ Pandoc fenced div 标题可用引号包裹（``::: warning "标题"``）——
        #   引号是语法标记而非标题内容。修复前引号原样上屏（``▪ WARNING "标题"``）。
        if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
            text = text[1:-1].strip()
        self._block_div_head_text = text
        self._block_div_fence_stack = [fence_len]
        self._block_div_depth = 1
        self._block_lines = []
        tokens.append(Token(TokenType.FENCED_DIV_OPEN, text, {
            "type": self._block_div_type, "head_text": text}))
        self._state = _State.FENCED_DIV

    def _feed_fenced_div_line(self, line: str, stripped: str, tokens: list[Token]):
        if not stripped or _is_empty_line(line):
            # ★ 空行在 fenced div 内：不关闭 div，发射空行标记作为一条空白线
            tokens.append(Token(TokenType.FENCED_DIV_LINE, "", {"type": self._block_div_type, "empty": True}))
            self._block_lines.append("")  # 供流式预览
            return
        fence = stripped.strip()
        if len(fence) >= 3 and fence == ':' * len(fence):
            # 纯冒号闭合栅栏：长度 >= 栈顶（最内层开启栅栏）即关闭最内层
            # 容器；栈空后关闭外层。长度不足的行不是闭合（保留为正文，交给
            # 子解析器按其自身语法处理）。
            stack = self._block_div_fence_stack
            if stack and len(fence) >= stack[-1]:
                stack.pop()
                self._block_div_depth = max(1, len(stack))
                if not stack:
                    self._emit_fenced_div_close(tokens)
                    return
                tokens.append(Token(TokenType.FENCED_DIV_LINE, stripped,
                                    {"type": self._block_div_type}))
                self._block_lines.append(stripped)
                return
        elif stripped.startswith(':::'):
            # 嵌套容器的开启行：记录其栅栏长度（供内层闭合判定），交由
            # 正文子解析器递归处理。
            inner_fence = len(stripped) - len(stripped.lstrip(':'))
            self._block_div_fence_stack.append(max(3, inner_fence))
            self._block_div_depth = len(self._block_div_fence_stack)
        tokens.append(Token(TokenType.FENCED_DIV_LINE, stripped, {"type": self._block_div_type}))
        self._block_lines.append(stripped)  # 供流式预览

    def _emit_fenced_div_close(self, tokens: list[Token]) -> None:
        """关闭 fenced div：正文以完整 Markdown 语义子解析（挂 ``body_tokens``）。

        与 ``<details>`` / 告示块同一机制——容器正文支持列表 / 代码块 / 引用 /
        嵌套容器，渲染层整体缩进显示；``body_lines`` 保留原始行供流式预览。
        """
        body_lines = list(self._block_lines)
        # 去尾部空行（与 details / fenced 告示一致）
        while body_lines and not body_lines[-1].strip():
            body_lines.pop()
        self._block_lines = []
        self._block_div_depth = 0
        self._block_div_fence_stack = []
        meta: dict[str, Any] = {"type": self._block_div_type,
                      "head_text": self._block_div_head_text}
        self._block_div_head_text = ""
        if self._block_div_attrs:
            # 属性块透传给渲染层（终端渲染忽略 id；类名已作为 type）
            meta["attrs"] = self._block_div_attrs
            self._block_div_attrs = {}
        if body_lines:
            body_tokens = self._parse_sub_blocks(body_lines)
            if body_tokens:
                meta["body_tokens"] = body_tokens
            meta["body_lines"] = body_lines
        tokens.append(Token(TokenType.FENCED_DIV_CLOSE, "", meta))
        self._state = _State.NORMAL

    # ── 缩进代码块 ─────────────────────────────────────

    def _emit_code_line(self, content: str, tokens: list[Token]) -> None:
        """发射 CODE_LINE 并记录到预览缓冲（供流式预览整块重渲染）。

        ★ 预览缓冲上限：超过 ``_PREVIEW_CODE_LINES_MAX`` 行时丢弃最旧的行并
        累加 ``_preview_code_dropped``——预览显示侧本就只保留尾部
        ``_PREVIEW_MAX_LINES`` 行并给出省略提示，无上限的累积会长期占用内存、
        且每次 ``peek_pending`` 的整块 join 退化为 O(全文)。
        """
        tokens.append(Token(TokenType.CODE_LINE, content))
        self._preview_code_lines.append(content)
        if len(self._preview_code_lines) > self._PREVIEW_CODE_LINES_MAX:
            drop = len(self._preview_code_lines) - self._PREVIEW_CODE_LINES_MAX
            del self._preview_code_lines[:drop]
            self._preview_code_dropped += drop

    def _start_indented_code(self, line: str, tokens: list[Token]):
        self._state = _State.INDENTED_CODE
        self._preview_code_lines = []
        self._preview_code_dropped = 0
        self._indented_code_pending_blanks = 0
        tokens.append(Token(TokenType.CODE_FENCE_OPEN, "", {
            "lang": "text", "indented": True, "attrs": "",
        }))
        # ★ 列表项上下文中的缩进代码块：内容缩进 = 列表内容列 + 4（CommonMark
        #   —— ``- a\\n\\n      code`` 的代码内容是 ``code``；修复前固定剥离 4
        #   个空格，内容多出列表内容列宽的前导空格）。仅在行首确有该缩进时
        #   采用，否则回退标准 4 空格（避免把文档级缩进代码块误裁）。
        pad = 4
        content_col = self._last_list_content_col
        if content_col and content_col > 0:
            deep = content_col + 4
            if line[:deep] == ' ' * deep:
                pad = deep
        self._indented_code_pad = pad
        if line[:pad] == ' ' * pad:
            content = line[pad:]
        elif line[:4] == '    ':
            content = line[4:]
        else:
            content = line[1:] if line else ''
        self._emit_code_line(content.rstrip('\n'), tokens)

    # ── 缩写定义 ───────────────────────────────────────

    def _handle_abbreviation(self, stripped: str) -> bool:
        if not stripped.startswith('*['):
            return False
        if ']:' not in stripped:
            return False
        close_bracket = stripped.find(']:')
        if close_bracket <= 2:
            return False
        abbr = stripped[2:close_bracket].strip().upper()
        full_text = stripped[close_bracket + 2:].strip()
        if not abbr or not full_text:
            return False
        self._ctx.abbr_map[abbr] = full_text
        return True

    # ── 列表项检测 ─────────────────────────────────────

    @staticmethod
    def _parse_list_item_checkbox(text: str) -> tuple[str, bool, bool, bool]:
        """检测列表项是否为任务列表（checkbox），保留 checkbox 前缀在文本中。

        is_todo() 在下游渲染层通过扫描文本开头的 [ ]/[x]/[-] 来渲染勾选框，
        因此必须保留 checkbox 标记在 content 中。

        ★ GFM 规范：任务列表标记 ``[ ]`` / ``[x]`` / ``[-]`` 后**必须**跟至少
        一个空白字符或行尾，否则不是任务项（``- [x]done`` 是普通列表项，文本
        原样保留）。修复前只检查 ``[x]`` 本身、不检查其后字符，导致
        ``- [x]done`` 被误判为任务项、渲染层跳过 4 个字符而**吞掉正文首字符**
        （``done`` → ``one``）。

        Returns:
            (text, is_todo, is_checked, is_cancelled)
            — text 保留 '[x] ' / '[ ] ' / '[-] ' 前缀
        """
        t = text.strip()
        if (len(t) >= 3 and t[0] == '[' and t[2] == ']'
                and (len(t) == 3 or t[3] in ' \t')):
            if t[1] in ' xX':
                return text, True, t[1] in 'xX', False
            if t[1] in '-~':
                # 取消态标记：``[-]``（GFM/Todo.txt 风格）与 ``[~]``
                # （Drawer/Obsidian 风格）等同——渲染层统一显示为 ``[~]``。
                return text, True, False, True
        return text, False, False, False

    def _try_ul_item(self, stripped: str, line: str) -> dict | None:
        try:
            indent = 0
            for ch in line:
                if ch in ' \t':
                    indent += 1
                else:
                    break
            content = _strip_left(stripped)
            if (len(content) >= 2 and content[0] in ('-', '*', '+')
                    and content[1] in ' \t'):
                text = _rstrip_line(_strip_marker_spaces(content[1:]))
                text, todo, checked, cancelled = self._parse_list_item_checkbox(text)
                return {
                    'indent': indent,
                    'text': text,
                    'todo': todo,
                    'checked': checked,
                    'cancelled': cancelled,
                }
            return None
        except Exception:
            _logger.debug("_try_ul_item异常，返回None", exc_info=True)
            return None

    def _try_ol_item(self, stripped: str, line: str,
                     allocate: bool = True) -> dict | None:
        """识别有序列表项（``1.`` / ``1)`` / Pandoc 自动编号 ``#.`` / ``#)``）。

        ``allocate=False`` 供流式预览使用：``#.`` 的自动编号只读取当前计数、
        不推进（预览每帧都会重解析，推进计数会让真实编号跳号）。
        """
        try:
            indent = 0
            for ch in line:
                if ch in ' \t':
                    indent += 1
                else:
                    break
            content = _strip_left(stripped)
            # ── Pandoc 自动编号列表 ``#.`` / ``#)`` ──
            # 编号由列表位置决定（``#. a`` / ``#. b`` → 1. / 2.），显式编号项
            # 会重置后续自动编号。修复前整行按普通文本上屏（``#. a``）。
            if (len(content) >= 3 and content[0] == '#'
                    and content[1] in '.)' and content[2] in ' \t'):
                delimiter = content[1]
                number = self._auto_numbers.get(indent, 1)
                if allocate:
                    self._auto_numbers[indent] = number + 1
                text = _rstrip_line(_strip_marker_spaces(content[2:]))
                text, todo, checked, cancelled = (
                    self._parse_list_item_checkbox(text))
                return {
                    'indent': indent,
                    'number': number,
                    'text': text,
                    'start': number,
                    'todo': todo,
                    'checked': checked,
                    'cancelled': cancelled,
                    'delimiter': delimiter,
                    'marker_width': len(str(number)) + 2,
                    'auto': True,
                }
            i = 0
            num_str = ''
            while i < len(content) and content[i].isdigit():
                num_str += content[i]
                i += 1
            if not num_str:
                return None
            # 支持 "1. " 和 "1) " 两种有序列表标记
            if i < len(content) and content[i] in ".')":
                delimiter = content[i]
                i += 1
                if i < len(content) and content[i] in ' \t':
                    text = _rstrip_line(_strip_marker_spaces(content[i:]))
                    number = int(num_str)
                    if allocate:
                        # 显式编号项为**同一缩进层级**的后续 ``#.`` 提供起点
                        self._auto_numbers[indent] = number + 1
                    text, todo, checked, cancelled = self._parse_list_item_checkbox(text)
                    # marker_width：含缩进后的标记宽度（"1. "=3, "1) "=3, "12. "=4）
                    marker_width = len(num_str) + 2  # digit + delimiter + ' '
                    return {
                        'indent': indent,
                        'number': number,
                        'text': text,
                        'start': number,
                        'todo': todo,
                        'checked': checked,
                        'cancelled': cancelled,
                        'delimiter': delimiter,
                        'marker_width': marker_width,
                    }
            return None
        except Exception:
            _logger.debug("_try_ol_item异常，返回None", exc_info=True)
            return None

    # ── Pandoc example list（``(@)`` / ``(@label)``）────

    def _example_number(self, label: str, allocate: bool = True) -> int:
        """取/分配 example list 编号（``allocate=False`` = 纯读预览）。"""
        if label:
            existing = self._example_numbers.get(label)
            if existing is not None:
                return existing
            if not allocate:
                return self._example_next
            number = self._example_next
            self._example_numbers[label] = number
            self._example_next = number + 1
            return number
        number = self._example_next
        if allocate:
            self._example_next = number + 1
        return number

    def _try_example_item(self, stripped: str, line: str,
                          allocate: bool = True) -> dict | None:
        """识别 Pandoc example list 项 ``(@)`` / ``(@label)``。

        语义等同编号列表项：``(@)`` 依次编号，``(@label)`` 首次出现时分配编号、
        再次出现沿用（标签稳定）。``allocate=False`` 供流式预览使用（不推进
        编号计数）。
        """
        try:
            content = _strip_left(stripped)
            parsed = _parse_example_marker(content)
            if parsed is None:
                return None
            label, close = parsed
            rest = content[close + 1:]
            indent = 0
            for ch in line:
                if ch in ' \t':
                    indent += 1
                else:
                    break
            number = self._example_number(label, allocate)
            text = _rstrip_line(_strip_marker_spaces(rest))
            text, todo, checked, cancelled = self._parse_list_item_checkbox(text)
            return {
                'indent': indent,
                'number': number,
                'text': text,
                'start': number,
                'todo': todo,
                'checked': checked,
                'cancelled': cancelled,
                'delimiter': '.',
                'marker_width': len(str(number)) + 2,
            }
        except Exception:
            _logger.debug("_try_example_item异常，返回None", exc_info=True)
            return None

    # ── 定义列表 ───────────────────────────────────────

    def _definition_starts_block(self, text: str) -> bool:
        """定义项正文是否以**块级结构**起始（列表 / 表格 / 代码 / 引用…）。

        命中时定义正文改走「块级容器收集」。仅识别行首可确定的块级标记；
        普通文本（含行内格式）仍走行内渲染。
        """
        if not text or not text.strip():
            return False
        t = text.lstrip(' \t')
        if not t:
            return False
        if _is_list_item_start(t):
            return True
        if t[0] in ('|', '+', '>', '$', '<', '`', '~'):
            return self._may_start_list_block(t)
        if t.startswith(':::') or t.startswith('!!!') or t.startswith('???'):
            return True
        return False

    @staticmethod
    def _definition_marker_width(term: str) -> int:
        """定义标记 ``Term: `` 的显示列宽（块级正文的内容列缩进用）。

        术语可含行内 Markdown（``**Term**``）与 CJK——按渲染后纯文本的终端
        显示宽度计算，保证块级正文与该标记对齐。
        """
        try:
            from .inline_nodes import render_inline_to_text
            from .inline_parser import _InlineParser
            from ._utils import cjk_display_width
            plain = render_inline_to_text(_InlineParser(term or "").parse())
            return max(2, cjk_display_width(plain or "") + 2)
        except Exception:
            return max(2, len(term or "") + 2)

    def _try_definition(self, stripped: str) -> str | None:
        try:
            i = 0
            while i < len(stripped) and stripped[i] in ' \t':
                i += 1
            # ★ 定义标记：Pandoc 允许 ``:``（冒号）或 ``~``（波浪号）后跟空白
            #   （``Term`` / ``: def`` / ``~ def`` 同义）；``:emoji:`` 等无空白
            #   形态不受影响。
            if (i < len(stripped) and stripped[i] in ':~'
                    and i + 1 < len(stripped) and stripped[i + 1] in ' \t'):
                rest = stripped[i + 1:].strip()
                return rest if rest else None
            return None
        except Exception:
            _logger.debug("_try_definition异常，返回None", exc_info=True)
            return None

    # ── 脚注定义 ───────────────────────────────────────

    def _try_fn_def(self, stripped: str) -> dict | None:
        try:
            if stripped[0] != '[':
                return None
            close = stripped.find(']:')
            if close <= 2 or close > 100:
                return None
            ref_id = stripped[1:close]
            if not ref_id.startswith('^'):
                return None
            ref_id = ref_id[1:]
            content = stripped[close + 2:].strip()
            if ref_id and content:
                return {'ref_id': ref_id, 'content': content}
            if ref_id:
                # ★ GFM 脚注：``[^1]:`` 单独一行表示定义内容在后续缩进块中
                #   （列表 / 代码块 / 引用 / 表格 / 多段落）。修复前要求同一
                #   行必须有内容——空定义行被当正文渲染（``[1]:`` 泄漏），
                #   其后的缩进块（列表/代码）也全部冒到顶层。
                return {'ref_id': ref_id, 'content': ''}
            return None
        except Exception:
            _logger.debug("_try_fn_def异常，返回None", exc_info=True)
            return None

    #: 脚注续行中被视为「块级结构起点」的行首标记（含缩进剥离后的形态）。
    #: 命中时脚注转入块级渲染模式（内容按完整 Markdown 子解析）。
    _FN_BLOCK_STARTS: tuple = (
        '- ', '* ', '+ ', '> ', '#', '|', '```', '~~~', '$$', ':::', '!!!',
        '???', '<', '\\[',
    )

    @classmethod
    def _fn_line_starts_block(cls, text: str) -> bool:
        """缩进剥离后的续行是否开启一个块级结构。"""
        s = text.strip()
        if not s:
            return False
        if s.startswith(cls._FN_BLOCK_STARTS):
            return True
        if s[0].isdigit():
            j = 1
            while j < len(s) and s[j].isdigit():
                j += 1
            if j < len(s) and s[j] in '.):' and (
                    j + 1 >= len(s) or s[j + 1] == ' '):
                return True
        if len(s) >= 3 and s[0] in '-=_*' and all(c in (s[0], ' ') for c in s):
            return True
        return False

    @staticmethod
    def _strip_fn_indent(line: str) -> str:
        """去掉脚注定义续行的 4 空格 / 1 Tab 定义缩进（保留更深层缩进）。"""
        if line[:4] == '    ':
            return line[4:]
        if line[:1] == '\t':
            return line[1:]
        # 2 空格续行（部分实现允许）：只剥 2 列
        if line[:2] == '  ':
            return line[2:]
        return line

    def _append_fn_continuation(self, ref_id: str, line: str,
                                blank: bool) -> bool:
        """把一行缩进续行并入脚注定义（区分行内续行 / 块级内容）。

        返回 True 表示已消费该行。块级模式（``ctx.fn_blocks``）下按 ``\\n``
        保留每个原始行（不 strip 内部缩进），供渲染层子解析为完整 Markdown；
        行内模式保持既有「空格连接软换行」语义。
        """
        fn_map = self._ctx.fn_map
        prev = fn_map.get(ref_id)
        if prev is None:
            return False
        raw = _rstrip_line(line)
        cont = raw.strip()
        if not cont:
            return False
        blocks = getattr(self._ctx, 'fn_blocks', None)
        block_mode = blocks is not None and ref_id in blocks
        if not block_mode:
            stripped_line = self._strip_fn_indent(raw)
            if not prev.strip() or self._fn_line_starts_block(stripped_line):
                if blocks is not None:
                    blocks.add(ref_id)
                block_mode = True
        if block_mode:
            body = self._strip_fn_indent(raw)
            if blank and prev.strip():
                fn_map[ref_id] = prev + '\n\n' + body
            elif prev:
                fn_map[ref_id] = prev + '\n' + body
            else:
                fn_map[ref_id] = body
        else:
            sep = '\n\n' if blank else ' '
            fn_map[ref_id] = prev + sep + cont
        return True

    def _handle_fn_def(self, fn_info: dict, tokens: list[Token]):
        ref_id = fn_info['ref_id']
        content = fn_info['content']
        # ★ 只登记内容，不在定义处对 fn_order 定序——脚注编号顺序的唯一真源
        #   是「引用出现顺序」（见 ``_prescan_refs`` 同名修复）。定义行在解析
        #   时先于正文引用的**渲染**被处理，若在此处定序，一次性渲染 / 历史
        #   回放的编号会退化为「定义顺序」，与流式增量渲染（引用先入序）编号
        #   互换 → 同一文档两条路径不一致。未引用定义由文末列表按字母序补列。
        self._ctx.fn_map[ref_id] = content
        self._pending_fn_def = ref_id

    # ── 参考链接 ───────────────────────────────────────

    @staticmethod
    def _is_valid_ref_label(ref_id: str) -> bool:
        """链接定义标签是否合法（CommonMark）：不含未转义的 ``[`` / ``]``，
        且长度不超过 999 字符。

        用于 ``[label]: url`` 定义识别的第一道校验——修复前 ``[Foo][] 与
        [foo]: /url`` 这类**正文行**（行首 ``[`` 且行内含 ``]:``）会被整行
        吞掉并登记一条伪造定义（文末「引用链接」附录出现乱码条目、正文丢失）。
        """
        if not ref_id or len(ref_id) > 999:
            return False
        if '[' in ref_id or ']' in ref_id:
            return False
        return True

    def _try_ref_link(self, stripped: str) -> bool:
        try:
            if stripped[0] != '[':
                return False
            close = stripped.find(']:')
            if close <= 1:
                return False
            ref_id = stripped[1:close]
            # ★ 标签合法性（CommonMark）：不含未转义的 ``[`` / ``]``、长度 ≤ 999。
            #   修复前 ``[Foo][] 与 [foo]: /url`` 这类正文行会被整行吞掉并登记
            #   一条伪造定义（``ref_id`` 含方括号 → 文末「引用链接」附录出现
            #   乱码条目）。
            if not self._is_valid_ref_label(ref_id):
                return False
            if '^' in ref_id:
                return False
            rest = stripped[close + 2:].strip()
            dest = self._parse_ref_destination(rest) if rest else None
            if dest is not None:
                url, after_url = dest
            else:
                url, after_url = "", ""
            title = ''
            if after_url and after_url[0] in '"\'':
                quote = after_url[0]
                end = after_url.find(quote, 1)
                if end > 0:
                    title = after_url[1:end]
            if url and ref_id:
                ref_key = normalize_ref_label(ref_id)
                self._ctx.ref_map[ref_key] = (url, title)
                # 同行无标题 → 下一行可能是缩进标题（CommonMark 允许标题写在
                # 定义的下一行）；记录待定，下一行若为标题行则补全。
                self._pending_ref_title = ref_key if not title else None
                self._pending_ref_def = None
                return True
            if ref_id and not rest:
                # ``[id]:`` 独占一行 → URL 在下一行（CommonMark 允许定义的
                # 目标写在下一行）；记录待定，下一行若是缩进 URL 则补全。
                self._pending_ref_title = None
                self._pending_ref_def = normalize_ref_label(ref_id)
                self._pending_ref_def_text = stripped.rstrip()
                return True
            self._pending_ref_title = None
            self._pending_ref_def = None
            self._pending_ref_def_text = ""
            # 目标为空且无下一行形态 → 非定义（按段落文本处理，不静默丢弃）
            return False
        except Exception:
            _logger.debug("_try_ref_link异常，返回False", exc_info=True)
            return False

    @staticmethod
    def _try_ref_title_line(line: str) -> str | None:
        """参考式链接定义「下一行标题」行 → 标题文本（否则 ``None``）。

        CommonMark 链接定义允许标题写在 URL 的**下一行**（缩进不超过 3 空格，
        用 ``"`` / ``'`` / ``(`` 定界，标题后仅允许空白）。本方法不消费行、
        不改状态——调用方据返回值决定是否把该行并入定义（而非输出为正文）。
        """
        if not line:
            return None
        # 缩进须 ≤ 3 空格（Tab 缩进不属于标题行）
        i = 0
        n = len(line)
        while i < n and line[i] == ' ':
            i += 1
        if i > 3:
            return None
        if i >= n or line[i] in ('\t',):
            return None
        stripped = line[i:].rstrip('\n').rstrip()
        if len(stripped) < 2:
            return None
        opener = stripped[0]
        if opener in ('"', "'"):
            closer = opener
        elif opener == '(':
            closer = ')'
        else:
            return None
        body = stripped[1:]
        out: list[str] = []
        j = 0
        m = len(body)
        while j < m:
            c = body[j]
            if c == '\\' and j + 1 < m:
                nxt = body[j + 1]
                if nxt in _REF_TITLE_ESCAPABLE:
                    out.append(nxt)
                    j += 2
                    continue
                out.append(c)
                j += 1
                continue
            if c == closer:
                if body[j + 1:].strip():
                    return None  # 标题后还有内容 → 非标题行
                return ''.join(out)
            if closer == ')' and c == '(':
                return None  # 圆括号标题内不允许未转义的 ``(``
            out.append(c)
            j += 1
        return None

    def _try_ref_def_url_line(self, line: str) -> tuple[str, str] | None:
        """参考式链接定义「下一行 URL」行 → ``(url, title)``（否则 ``None``）。

        CommonMark 允许链接定义的目标写在 ``[id]:`` 的**下一行**（缩进不超过
        3 空格）；同行还可跟标题。本方法不消费行、不改状态。
        """
        if not line:
            return None
        i = 0
        n = len(line)
        while i < n and line[i] == ' ':
            i += 1
        if i > 3 or i >= n or line[i] == '\t':
            return None
        stripped = line[i:].rstrip('\n').rstrip()
        if not stripped or stripped[0] in '[\'"(':
            return None
        dest = self._parse_ref_destination(stripped)
        if dest is None:
            return None
        url, after = dest
        title = ''
        if after and after[0] in '"\'':
            quote = after[0]
            end = after.find(quote, 1)
            if end > 0:
                title = after[1:end]
        return url, title


    # ── 块刷出 ─────────────────────────────────────────

    _FLUSH_DISPATCH: dict[_State, str] = {
        _State.CODE_FENCE: '_flush_code_fence',
        _State.MATH_BLOCK: '_flush_math_block',
        _State.DISPLAY_MATH_BLOCK: '_flush_math_block',
        _State.MERMAID_BLOCK: '_flush_mermaid_block',
        _State.DETAILS_BLOCK: '_flush_details_block',
        _State.INDENTED_CODE: '_flush_indented_code',
        _State.FENCED_DIV: '_flush_fenced_div',
        _State.HTML_BLOCK: '_flush_html_block',
        _State.TABLE_ACTIVE: '_flush_table',
        _State.FRONT_MATTER: '_flush_front_matter',
    }

    def _flush_code_fence(self, tokens: list[Token]):
        if self._block_lines:
            for l in self._block_lines:
                tokens.append(Token(TokenType.CODE_LINE, l))
        tokens.append(Token(TokenType.CODE_FENCE_CLOSE, "",
                            {"lang": self._block_lang}))

    def _flush_math_block(self, tokens: list[Token]):
        source = '\n'.join(self._block_lines)
        tokens.append(Token(TokenType.MATH_BLOCK_CLOSE, source,
                            {"source": source}))

    def _flush_mermaid_block(self, tokens: list[Token]):
        source = ''.join(self._block_lines).strip()
        tokens.append(Token(TokenType.MERMAID_BLOCK_CLOSE, source))

    def _flush_details_block(self, tokens: list[Token]):
        self._emit_details_close(tokens)

    def _flush_indented_code(self, tokens: list[Token]):
        tokens.append(Token(TokenType.CODE_FENCE_CLOSE, "", {
            "lang": "text", "indented": True,
        }))

    def _flush_fenced_div(self, tokens: list[Token]):
        self._emit_fenced_div_close(tokens)

    def _flush_html_block(self, tokens: list[Token]):
        if self._emit_html_structured(tokens):
            return
        for raw in self._html_lines:
            tokens.append(Token(TokenType.HTML_BLOCK_LINE, raw,
                                {"tag": self._block_html_tag}))
        self._html_lines = []
        tokens.append(Token(TokenType.HTML_BLOCK_CLOSE, "",
                            {"tag": self._block_html_tag}))

    def _flush_table(self, tokens: list[Token]):
        if self._table_rows and self._table_alignments:
            self._emit_table(tokens)
        elif self._table_pending_rows:
            self._emit_pending_table(tokens)

    def _flush_block(self, tokens: list[Token]):
        """刷出当前非 NORMAL 状态的块（dispatch 模式）。"""
        handler_name = self._FLUSH_DISPATCH.get(self._state)
        if handler_name is not None:
            handler = getattr(self, handler_name)
            handler(tokens)
        self._state = _State.NORMAL


# ═══════════════════════════════════════════════════════════
# HTML 块级结构解析辅助（``<table>`` / ``<pre>`` / ``<dl>`` / ``<ul>`` → Token）
# ═══════════════════════════════════════════════════════════
# 字符级 HTML 扫描实现已抽至 ``renderer._block_html``（自成一体的职责）；
# 此处 re-export 保持既有 ``from ._block_parser import ...`` 导入路径兼容。
from ._block_html import (  # noqa: E402
    _HTML_LIST_STRUCT_TAGS,
    _after_open_tag_text,
    _html_close_split,
    _extract_html_cell_aligns,
    _extract_html_cells,
    _extract_html_tag_text,
    _html_int_attr,
    _html_pre_language,
    _html_span_attr,
    _iter_html_cells,
    _iter_html_tag_blocks,
    _layout_html_table_rows,
    _parse_html_dl_items,
    _parse_html_list_items,
    _strip_inline_code_tags,
)

__all__ = [
    "RegexFreeBlockParser",
    # 兼容面：HTML 扫描辅助 re-export
    "_iter_html_tag_blocks",
    "_iter_html_cells",
    "_extract_html_cells",
    "_extract_html_cell_aligns",
    "_html_span_attr",
    "_layout_html_table_rows",
    "_html_pre_language",
    "_after_open_tag_text",
    "_html_close_split",
    "_strip_inline_code_tags",
    "_html_int_attr",
    "_parse_html_dl_items",
    "_extract_html_tag_text",
    "_HTML_LIST_STRUCT_TAGS",
    "_parse_html_list_items",
]
