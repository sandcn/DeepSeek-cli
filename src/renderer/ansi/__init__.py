r"""ansi — 自绘 ANSI 内容引擎（零第三方渲染依赖，复用解析层）。

``AnsiStreamRenderer`` 是 TUI 内容路径的入口（流式 Markdown 渲染器）：
  write(chunk) → RecursiveDescentParser.feed → TokenPipeline（CodeBlockBatcher/
  HeadingAnchorFilter/TokenStreamOptimizer）→ AnsiRenderEngine → AnsiLine 追加。

子模块：
  engine.py  — AnsiRenderEngine（token → AnsiLine）
  inline.py  — 行内格式（粗体/斜体/行内码/链接）
  blocks.py  — 标题/列表/引用/告示/折叠块
  _html_block.py — HTML 块语义化（原始内容隐藏 / 控件 / 居中 / 媒体行）
  code.py    — 代码块（pygments → 256 色）
  table.py   — 表格（wcswidth 对齐 + 框线）
  mermaid.py / math.py — 图表/公式终端渲染（_mermaid_render / _math_latex）
  _math_box.py / _math_style.py / _math_letters.py / _math_cmds.py /
  _math_env.py — 公式排版的布局原语 / 样式 / Unicode 字母族 / 命令 / 环境
  _math_tex.py — TeX 原语与旧式结构（\over/\atop/\choose/\matrix/\cases/CD…）
  _math_macros.py — 宏定义与展开（\def/\newcommand/\let/条件/工具命令）
  _math_html.py — HTML/链接/盒子类命令的终端映射（\href/\url/\html*…）
  _mathml.py — MathML → LaTeX → 二维排版（HTML ``<math>`` 块与行内公式）
  helpers.py — Run/AnsiLine 模型 + 换行/截断/ANSI→Style
"""

from __future__ import annotations

from .helpers import Run, AnsiLine, wrap_line, truncate_line, ansi_to_line
from .style import Style
from .blocks import has_block_markers as _has_block_markers
from .inline import (
    render_inline, use_render_context, _last_typo_pos, _TYPO_LOOKBACK,
)
from .engine import (
    AnsiRenderEngine, apply_token_prefixes, apply_prefix_stack,
)
from ._preview_cache import LinePreviewCache
from ._line_delims import ParagraphBoundaryScanner
from .table import TablePreviewCache
from src.renderer.types import TokenType, Token

#: 预览单行字符上限——活动行（每次 write 变化的未换行行）超过该长度时只渲染
#: 尾部窗口，把单帧渲染成本封顶（避免超长无换行行逐字符增长导致的累计 O(n²)）。
#: 历史行经 ``LinePreviewCache`` 前缀复用只渲染一次，不受此影响。
_PREVIEW_MAX_LINE_CHARS = 4096

#: **含行内格式**的活动行预览窗口上限：行内解析成本与行长成正比（纯文本走
#: 单 Run 快路径不受此限），而格式密集行每帧重解析整行会累计 O(n²)（22500
#: 字符格式密集段落实测 30s）。取比 ``_PREVIEW_MAX_LINE_CHARS`` 更小的独立
#: 窗口，把单帧解析成本降到可忽略量级。
_FORMAT_ACTIVE_MAX_CHARS = 2048

#: 格式活动行「逐帧实时刷新」的长度上限：短于此值渲染成本可忽略（<1ms），
#: 保持逐帧实时（流式观感）；超过后按 ``长度//8`` 节流刷新（刷新次数 ~O(log n)，
#: 总成本与长度线性），避免超长单行每帧全量重解析。
_FORMAT_ACTIVE_FULL_LIMIT = 512

#: 段落「整段解析」预览的帧成本节流参数：存在跨软换行的未闭合行内标记时
#: （如 ``**粗体`` 从首行延续到段尾），行级增量缓存不可用，整段必须一起解析
#: ——长段落每帧重解析退化为 O(n²)（200 行 × 每行裸 URL 实测每帧 ~4ms、
#: 累计数秒）。与 ``_render_format_active_line`` 同一策略：同一段落追加时按
#: ``clamp(上次字符数 // 16, 64, 512)`` 节流（刷新次数 ~O(log n)，总成本线性）；
#: 跨段落 / 预览滑窗（非追加）不节流，避免复用陈旧行。
#:
#: ``_PARAGRAPH_WHOLE_MIN_CHARS``：短于该字符数的段落整段解析成本可忽略
#: （<0.1ms），**逐帧实时刷新**（保持「预览与提交一致」的既有契约）；仅较长
#: 段落才按增长节流。取 256（与 ``_FORMAT_ACTIVE_FULL_LIMIT`` 同量级——
#: 该阈值以下单帧渲染成本低于感知阈值）。
_PARAGRAPH_WHOLE_MIN_CHARS = 256
_PARAGRAPH_WHOLE_STEP_DIV = 16
_PARAGRAPH_WHOLE_STEP_MIN = 64
_PARAGRAPH_WHOLE_STEP_MAX = 512

#: 整段解析节流「新增文本不得含」的触发字符：核心行内触发字符去掉 ``:``
#: ——emoji 短代码（``:name:``）不跨行、只影响活动行自身，节流允许其滞后；
#: 其余字符（``*`` / ``_`` / ``~`` / 反引号 / ``[`` / ``<`` / ``&`` / ``$``
#: / ``\`` / ``{`` / ``|`` / ``%`` / ``+`` / ``=`` / ``^`` / ``@`` / ``!``）
#: 均可能闭合/开启跨行结构或补全前文，出现即必须重渲染。
_WHOLE_DELTA_FORBIDDEN = frozenset(
    ch for ch in "\\`:*_~=$[<!&^@+|{%" if ch != ":"
)

#: 行内「触发位置」元数据缓存（唯一真源 ``inline_parser``）：核心格式触发
#: 字符（不含裸 URL 首字母）/ 裸 URL 首字母 / 裸 URL 前缀。惰性初始化避免
#: 模块导入顺序耦合。
_TRIGGER_META_CACHE: tuple | None = None

#: 段落增量扫描的向前回看字符数（覆盖裸 URL 前缀跨增量边界的情形，如
#: ``ht`` + ``tp://x``；取最长前缀 ``https:`` 的长度）。
_TRIGGER_LOOKBACK = 7


def _trigger_meta() -> tuple:
    """行内「触发位置」元数据（核心字符 / 裸 URL 首字母 / 裸 URL 前缀）。

    唯一真源 ``src.renderer.inline_parser``（与解析器的兴趣位置表、快速判否
    ``text_has_inline_markup`` 同口径），惰性导入并缓存。
    """
    global _TRIGGER_META_CACHE
    if _TRIGGER_META_CACHE is None:
        from src.renderer.inline_parser import (
            _CORE_FORMAT_CHARS, _URL_LETTERS, _URL_PREFIXES,
        )

        _TRIGGER_META_CACHE = (
            frozenset(_CORE_FORMAT_CHARS), tuple(_URL_LETTERS), tuple(_URL_PREFIXES),
        )
    return _TRIGGER_META_CACHE


def _last_core_trigger_pos(text: str) -> int:
    """``text`` 中最后一个核心格式触发字符的下标（无则 -1）。

    对每个核心字符做一次 C 级 ``str.rfind``（18 个）——对短增量文本
    （高频写入下每次 write 的 delta）远快于逐字符 Python 循环。
    """
    pos = -1
    for ch in _trigger_meta()[0]:
        idx = text.rfind(ch)
        if idx > pos:
            pos = idx
    return pos


def _last_url_prefix_pos(text: str) -> int:
    """``text`` 中最后一个裸 URL 前缀起点的下标（无则 -1）。

    前缀 ``http:`` / ``https:`` / ``ftp:`` / ``ftps:`` / ``www.`` 大小写不敏感
    （用一次 ``str.lower`` 副本匹配）——仅当文本含 ``h/H/f/F/w/W`` 字母时才
    生成小写副本（否则直接 -1）。
    """
    _, url_letters, url_prefixes = _trigger_meta()
    has_letter = False
    for ch in url_letters:
        if ch in text:
            has_letter = True
            break
    if not has_letter:
        return -1
    low = text.lower()
    pos = -1
    for prefix in url_prefixes:
        idx = low.rfind(prefix)
        if idx > pos:
            pos = idx
    return pos


#: 空样式单例（纯文本段落行复用；``Style()`` 为不可变值对象，等价）。
_EMPTY_STYLE = Style()

#: 预览分段空行单例（列表项内块级容器预览补 ``TokenStreamOptimizer`` 挂起
#: 的空行用）：跨帧复用同一只读行对象，``take_preview_lines`` 的元素身份快照
#: 才能在「内容未变」帧命中（新建空行对象每帧身份不同 → 快照每帧失效）。
_PREVIEW_BLANK_LINE = AnsiLine()

#: 数学块预览的源码增长阈值（长源码的节流基数，见 ``_throttle_preview``）。
_MATH_PREVIEW_REFRESH_STEP = 24

#: 节流预览「逐帧刷新」的源码长度上限：源码短于该值时排版成本可忽略（<1ms），
#: 保持逐帧实时刷新；超过后按 ``len//8`` 节流（刷新次数 ~O(log n)，总成本与
#: 长度线性）。若一律按固定步长节流，短块（常见的小公式/小图）会出现「最后
#: 几十字符不刷新」的明显滞后。
_PREVIEW_THROTTLE_FULL_LIMIT = 48

#: 容器块（告示 / <details> / fenced div）预览「逐帧刷新」的正文行数上限：
#: 正文行数短于该值时逐帧实时刷新（渲染成本可忽略）；超过后按 ``行数//8``
#: 节流，活动行增长按字符节流（见 ``_throttle_container_preview``）。
_CONTAINER_PREVIEW_FULL_LINES = 48

#: 列表项内块级容器预览的节流槽键（唯一实例；解析器同一时刻只收集一个
#: 列表项内块级容器）。
_LIST_BLOCK_THROTTLE_KEY = ("list_block",)

#: 代码块**活动行**（未换行尾行）预览的窗口上限：超长活动行只渲染尾部该
#: 字符数。pygments 高亮成本与行长度成正比，流式期间每帧对**整行**重解析
#: 会退化为 O(n²)（minified JSON / base64 / 长 URL 单行可达数十万字符）；
#: 取较小的独立窗口既保证「最新内容始终可见」（始终显示尾部），又把单帧
#: 成本封顶（与段落/HTML 的 ``_PREVIEW_MAX_LINE_CHARS`` 解耦——后者对
#: 纯文本有快速路径，代码高亮没有）。
_CODE_ACTIVE_MAX_CHARS = 512

#: 代码块活动行的**帧成本节流起点**（字符）：活动行长度超过该值后不再逐帧
#: 重渲，而是按增长步长刷新（见 ``_code_active_throttled``）。取较大阈值
#: （32KB）——中等长度行（数 KB 级）保持逐帧实时（流式观感），只有真正超长
#: 的 minified 单行（数十万字符，词法器按字符出 token）才节流。
_CODE_ACTIVE_THROTTLE_MIN = 32768

#: 活动行节流的步长上限（字符）：保证预览滞后不超过尾部窗口的一半——
#: 「活动行最新内容可见」的既有契约在节流后仍成立（窗口化只显示尾部
#: ``_CODE_ACTIVE_MAX_CHARS`` 字符，滞后 ≤ 其一半）。
_CODE_ACTIVE_THROTTLE_MAX_STEP = 256

#: 数学块预览的源码长度上限：超过后预览降级为提示框（二维排版成本随长度
#: 线性增长，超长公式即便节流也仍随长度增长；提交路径不受影响）。真实
#: LaTeX 公式远小于该值，超过基本为模型异常输出。
_MATH_PREVIEW_MAX_SRC = 1024

#: 预览子解析缓存容量（告示等容器正文的块级预览：内容未变化的帧复用结果）。
_PREVIEW_SUB_CACHE_MAX = 32

#: 预览截断提示行（``dropped`` → AnsiLine）的缓存容量上限。
_OMITTED_CACHE_MAX = 64

#: 代码块预览装饰行（围栏/标题）对象缓存容量上限——行对象跨帧稳定是 UI 行级
#: styled 缓存命中的前提（见 ``AnsiStreamRenderer._preview_fence_line``）。
_PREVIEW_DECOR_CACHE_MAX = 64


def _container_body_continuation(prev_body: list, body: list, delta: int) -> bool:
    """容器正文是否为「上一帧正文的继续」（追加 / 截断滑窗推进）。

    容器预览正文按 ``_PREVIEW_MAX_LINES`` 截断为**尾部窗口**：未达上限时
    逐行**追加**（窗口起点不动）；达到上限后窗口整体**右移**（每来一行，
    首行滑出）。``delta = total - prev_total`` 为新增行数。

    ★ 末行是「活动行」（渲染时尚未换行）——上一帧渲染时它可能只有部分内容，
    之后才补全，故**不纳入比较**（去掉 ``prev_body`` 末行再比对稳定行）。
    稳定行在追加时以上一帧为前缀（窗口起点 shift=0）；截断滑窗时窗口起点
    右移 ``delta`` 行（与上一帧稳定行的 ``delta`` 偏移对齐）——两种形态都
    判为继续。

    ``delta < 0``（新容器 / 行数回退）判定为**非继续**——强制重渲染，避免
    跨容器复用陈旧行（两个同类容器在同一帧内先后出现时，节流槽被前者占据）。
    """
    if delta < 0:
        return False
    if delta == 0:
        return list(body) == prev_body
    prev_stable = prev_body[:-1] if prev_body else []
    n = len(prev_stable)
    if n == 0 or delta >= n:
        return True  # 无稳定行可比 / 旧稳定行已全部滑出窗口
    # 追加：窗口起点不动，新正文以上一帧稳定行为前缀
    m = min(len(body), n)
    if m > 0 and list(body[:m]) == prev_stable[:m]:
        return True
    # 截断滑窗：窗口起点右移 delta 行，与上一帧稳定行的 delta 偏移对齐
    m2 = min(len(body), n - delta)
    if m2 > 0 and list(body[:m2]) == prev_stable[delta:delta + m2]:
        return True
    return False


def _plain_paragraph_line(text: str) -> "AnsiLine":
    """无行内触发字符的段落行（与 ``blocks.render_paragraph_line`` 快路径产出等价）。

    ``render_inline`` 对不产生行内格式节点的文本直接返回单 Run
    （``Run(text, Style())``），故此处等价构造，省去每帧 O(窗口长度) 的
    触发字符扫描。仅在调用方**已验证**文本无触发位置时使用；空文本与常规
    路径一致返回空行。
    """
    if not text:
        return AnsiLine()
    return AnsiLine([Run(text, _EMPTY_STYLE)])


def _runs_have_esc(runs) -> bool:
    """Run 序列是否含需要消毒的控制字符（``_sanitize_lines`` 判定用）。

    ★ 2026-10-23（用户报障：流式输出偶发写到下屏分割线）：判定范围从
    「ESC 或 BEL」扩展为 ``has_dangerous_control``（C0 除 ``\\t`` / DEL /
    C1）——修复前 ``\\x0b``（VT）/``\\x0c``（FF）/``\\x08``（BS）被当成
    干净文本打上 ``_esc_checked`` 标记并原样进入渲染，终端执行换行/回退
    使整屏错位一行。
    """
    from src._ansi_text import has_dangerous_control

    for r in runs:
        text = r.text
        if text and has_dangerous_control(text):
            return True
    return False


#: 末尾敏感的**行内定界符**字符：上一帧以它们结尾时，追加纯文本会改变该
#: 定界符的闭合资格（CommonMark right-flanking / 词内下划线规则），增量追加
#: 结果与整行重解析不一致。覆盖强调（``*`` / ``_``）、代码段（反引号）、
#: 删除线/下标（``~``）、上下标（``^``）、行内数学（``$``）、高亮/插入/
#: 着色等 span（``=`` / ``+`` / ``|`` / ``%``）与转义（``\\``）。
_TAIL_SENSITIVE_DELIMS = frozenset("`*_~^$=+|%\\")


def _tail_has_open_marker(text: str) -> bool:
    """文本尾部是否存在「可被纯文本续写补全」的未闭合结构。

    ``_render_format_active_line`` 的增量快路径只处理「新增纯文本」——若上一
    帧尾部有未闭合的 ``[`` / ``<`` / ``&`` / 反斜杠转义，新增字符（``]`` /
    ``>`` / ``;`` / 任意字符）会改变解析结果，必须回退整行重解析。扫描尾部
    128 字符（远超常见未闭合构造长度）保持 O(1) 成本。
    """
    n = len(text)
    if n == 0:
        return False
    start = n - 128 if n > 128 else 0
    tail = text[start:]
    if tail.endswith("\\"):
        return True
    # 括号 / 标签 / 实体：只关心「最后出现的开符号是否多于闭符号」
    if tail.count("[") > tail.count("]"):
        return True
    if tail.count("<") > tail.count(">"):
        return True
    # ★ 链接/图片目标与行内属性：``![alt](u`` 在闭合 ``)`` 到达前是普通文本
    #   （图片语法不成立）——若把 ``)`` 当纯文本追加到上一帧结果，预览会一直
    #   保留「未解析的原文 + 已剥离的强调标记」直到整行重渲。``{…}`` 同理
    #   （``[x]{.cls`` / `` `x`{.py`` 的闭合花括号会改变解析）。
    if tail.count("(") > tail.count(")"):
        return True
    if tail.count("{") > tail.count("}"):
        return True
    amp = tail.rfind("&")
    if amp >= 0 and ";" not in tail[amp:]:
        return True
    return False


def _tail_ends_with_delimiter(text: str) -> bool:
    """文本是否以**行内定界符**结尾（追加纯文本可能改变其解析）。

    定界符的闭合资格依赖**其后字符**（CommonMark flanking / 词内下划线
    规则）：``_x_`` 追加字母后变成 ``_x_g``，原本可闭合的 ``_`` 落入词内，
    强调整体失效、标记变字面。因此上一帧以定界符结尾时不能走「把新增纯文本
    直接追加到已渲染行」的快路径，必须整行重解析。

    典型缺陷（用户报告）：流式输入 ``...;`_resolve_g`` 时，上一帧
    ``...;`_resolve_`` 把 ``_resolve_`` 渲染为斜体 ``resolve``，直接追加
    ``g`` 得到 ``resolveg``；整行重解析应为字面 ``_resolve_g``（未闭合代码
    段内下划线不参与强调）——预览与一次性渲染不一致。
    """
    return bool(text) and text[-1] in _TAIL_SENSITIVE_DELIMS


def _delta_can_append_plain(prev: str, delta: str) -> bool:
    """增量 ``delta`` 是否为「不会改变行内解析结果」的纯文本追加。

    仅当以下条件全部成立时返回 True（调用方可直接把 ``delta`` 追加到上一帧
    渲染结果的尾部，免整行重解析）：

      - ``delta`` 不含任何核心行内格式触发字符（``_CORE_FORMAT_CHARS``）；
      - 拼接尾部（上一帧末 4 字符 + ``delta``）不触发智能排版（破折号 /
        省略号 / 箭头 / 分数 / emoji 短代码 / HTML 实体——跨增量边界形态）；
      - 拼接尾部不形成裸 URL 前缀（``http:`` / ``https:`` / ``ftp:`` /
        ``ftps:`` / ``www.``，含跨边界拼出 ``ww`` + ``w.`` 的形态）；
      - 上一帧尾部没有可被 ``delta`` 补全的未闭合结构（见
        ``_tail_has_open_marker``）；
      - 上一帧不以行内定界符结尾（见 ``_tail_ends_with_delimiter``——
        追加文本会改变该定界符的闭合/flanking 判定）。
    """
    if not delta:
        return False
    # 尾随双空格是硬换行（``<br>``）标记——追加文本会让它不再位于行尾，
    # 必须整行重解析。
    if prev.endswith("  "):
        return False
    if _tail_ends_with_delimiter(prev):
        return False
    if _last_core_trigger_pos(delta) >= 0:
        return False
    probe = prev[-4:] + delta
    if _last_typo_pos(probe) >= 0:
        return False
    if _last_url_prefix_pos(probe) >= 0:
        return False
    # URL 前缀可能跨更多字符（如上一帧以 ``ww`` 结尾、本帧 ``w.example``）；
    # 用 16 字符回看窗口再判一次（覆盖 ``https:`` 前的最长前缀）。
    probe16 = prev[-16:] + delta
    if _last_url_prefix_pos(probe16) >= 0:
        return False
    if _tail_has_open_marker(prev):
        return False
    return True


def _tail_text_window(lines: list[str], limit: int = 160) -> str:
    """行列表尾部窗口文本（≥ ``limit`` 字符，按行回退拼接）。

    整段节流的安全判定只需**尾部窗口**（``_tail_has_open_marker`` 扫描尾部
    128 字符、``endswith("  ")`` 只看行尾）——避免每帧对超长段落做 O(全文)
    的 ``"\\n".join`` 复制。
    """
    parts: list[str] = []
    total = 0
    for line in reversed(lines):
        parts.append(line)
        total += len(line) + 1
        if total >= limit:
            break
    if not parts:
        return ""
    parts.reverse()
    text = "\n".join(parts)
    if len(text) > limit:
        return text[-limit:]
    return text


def _whole_delta_keeps_rendered_rows(prev_tail: str, delta: str) -> bool:
    """整段解析节流：新增文本 ``delta`` 是否保持上一帧**已渲染行**不变。

    与 ``_delta_can_append_plain``（单行渲染结果可整体复用）相比更宽松：
    整段节流只要求「上一帧已渲染的完整行」不被新增内容改写，活动行本身
    允许滞后到下次刷新（节流语义）。故**不**把裸 URL 前缀作为拒绝条件
    ——URL 只影响活动行自身，且达到步长/段落闭合时必然刷新。

    安全条件：

      - ``prev_tail`` 不以双空格（硬换行 ``<br>``）结尾——新增文本会改变其语义；
      - ``delta`` 不含可能跨行/补全前文的触发字符（见 ``_WHOLE_DELTA_FORBIDDEN``）
        ——可能闭合或开启跨行结构，整段已渲染行会变化；
      - ``prev_tail`` 尾部无可被任意文本补全的未闭合结构（``[`` / ``<`` /
        ``&`` / 反斜杠）；
      - ``prev_tail`` 不以行内定界符结尾（``_tail_ends_with_delimiter``）——
        追加文本会改变该定界符的闭合/flanking 判定（``_x_`` + ``g`` →
        ``_x_g`` 词内下划线不再闭合强调）。

    ★ 不检查智能排版（破折号 / 省略号 / emoji 短代码等）的跨边界形态：这类
    改写只影响**活动行尾部**（节流允许其滞后到下次刷新，提交路径不受影响）；
    而 ``_last_typo_pos`` 对单个 ``:`` / ``&`` / ``(`` 也保守报真——URL
    （``https://…``）与普通文本会因此每帧被拒绝，节流失效。

    ``prev_tail`` 为上一帧源码的**尾部窗口**（``_tail_text_window``；判定只
    依赖尾部字符），非整段全文。

    判定为真时候选复用结果是「上一帧渲染行」（不含 delta）；调用方另按
    增长步长限制复用跨度。
    """
    if not delta:
        return True
    if prev_tail.endswith("  "):
        return False
    if _tail_ends_with_delimiter(prev_tail):
        return False
    for ch in _WHOLE_DELTA_FORBIDDEN:
        if ch in delta:
            return False
    if _tail_has_open_marker(prev_tail):
        return False
    return True


__all__ = [
    "AnsiStreamRenderer",
    "AnsiRenderEngine",
    "Run",
    "AnsiLine",
    "wrap_line",
    "truncate_line",
    "ansi_to_line",
]


#: 自带引用块前缀（``│ ``）的行级 Token 类型——不再叠加 ``bq_depth`` 前缀。
_BQ_PREFIXED_TOKEN_TYPES: frozenset = frozenset({
    TokenType.BLOCKQUOTE_OPEN,
    TokenType.BLOCKQUOTE_LINE,
    TokenType.BLOCKQUOTE_CLOSE,
})

#: 未闭合块预览的**特化增量渲染**分派表（Token 类型 → 渲染器方法名）。
#: 这些路径按块类型做行级增量渲染（代码高亮缓存 / 表格列宽复用 / 段落行级
#: 缓存…），**不经** ``AnsiRenderEngine.render``，因此不会自动带上「列表项
#: 内容缩进 / 引用块 ``│ `` 前缀」——调用方须经 ``apply_token_prefixes``
#: 显式补（见 ``_render_preview_token``）。
_PREVIEW_SPECIAL_METHODS: dict = {
    TokenType.CODE_BLOCK: "_render_code_preview",
    TokenType.TABLE: "_render_table_preview",
    TokenType.MATH_BLOCK_CLOSE: "_render_math_preview",
    TokenType.MERMAID_BLOCK_CLOSE: "_render_mermaid_preview",
    TokenType.FRONT_MATTER: "_render_front_matter_preview",
    TokenType.PARAGRAPH: "_render_paragraph_preview",
    TokenType.BLOCKQUOTE_LINE: "_render_blockquote_preview",
    TokenType.ADMONITION_CLOSE: "_render_admonition_preview",
    TokenType.DETAILS_CLOSE: "_render_details_preview",
    TokenType.FENCED_DIV_CLOSE: "_render_fenced_div_preview",
}


class AnsiStreamRenderer:
    """流式 ANSI 内容渲染器（TUI 内容路径）。

    复用解析层（RecursiveDescentParser + TokenPipeline + CodeBlockBatcher），
    渲染为 AnsiLine 追加到内部缓冲；``take_lines()`` 消费缓冲。

    Args:
        code_theme: pygments 代码主题名。
        width: 终端宽度（TOC 边框用；可由 set_width 更新）。
    """

    def __init__(self, code_theme: str = "monokai", width: int = 80):
        from src.renderer.recursive_parser import RecursiveDescentParser
        from src.renderer.types import RenderContext
        from src.renderer.pipeline import TokenPipeline
        from src.renderer.extensions import builtin_filter_factories, filter_factories

        self._ctx = RenderContext()
        self._parser = RecursiveDescentParser(ctx=self._ctx)
        self._pipeline = TokenPipeline()
        # 内置过滤器（渲染扩展注册表提供，可被禁用/替换）
        for _factory in builtin_filter_factories():
            try:
                self._pipeline.add_filter(_factory())
            except Exception:
                import logging as _logging

                _logging.getLogger(__name__).warning(
                    "内置 ANSI 渲染过滤器装配失败: %r", _factory, exc_info=True
                )
        # 扩展过滤器（插件经 ctx.renderer.register_filter 注册）
        for _factory in filter_factories():
            try:
                self._pipeline.add_filter(_factory())
            except Exception:
                import logging as _logging

                _logging.getLogger(__name__).warning(
                    "扩展 ANSI 渲染过滤器注册失败: %r", _factory, exc_info=True
                )
        self._engine = AnsiRenderEngine(code_theme=code_theme, width=width, ctx=self._ctx)
        self._code_theme = code_theme
        # ★ 流式预览：未闭合块（段落/代码块/表格/引用等）每次 write 后整块
        #   重渲染为预览行。使用**独立引擎实例**——预览渲染不污染主引擎的
        #   流式缓冲状态（引用/告示/代码等的 OPEN-LINE 缓冲）。
        self._preview_engine = AnsiRenderEngine(code_theme=code_theme, width=width, ctx=self._ctx)
        self._preview_lines: list[AnsiLine] = []
        #: 预览快照（``take_preview_lines`` 的稳定返回对象）：预览内容未变化的
        #: 帧返回**同一列表对象** → TUI 侧 ``preview_lines`` 引用不变，
        #: ChatView 的 use_memo（``id(preview_lines)``）与行 styled 缓存可命中，
        #: 免每帧复制列表 + 重建全部预览行元素。
        self._preview_snapshot: list[AnsiLine] | None = None
        # ★ 代码块预览增量高亮缓存（键 = (lang, theme/skip)；流式只追加时仅
        #   渲染新增行，显示侧再按 _PREVIEW_MAX_LINES 截断并给出省略提示）。
        self._code_preview_key: tuple | None = None
        self._code_preview_rows: list[AnsiLine] = []
        #: 上次预览渲染对应的源行数（``_code_preview_rows`` 覆盖的行数）——
        #: 用于增量渲染时定位「已确定行前缀」与活动行（最后一行）。
        self._code_preview_n = 0
        #: 上次重渲时活动行的字符长度（超长活动行的帧成本节流基准，见
        #: ``_code_active_throttled``）。
        self._code_active_len = 0
        # 代码块预览的增量 split 缓存：上次完整 content + 完整行列表——
        # 流式只追加时只 split 新增片段（避免每帧 O(全文) split/比较）。
        self._code_preview_content: str = ""
        self._code_preview_full_src: list[str] = []
        # ★ 表格预览的行级增量缓存（列宽 + 行渲染复用）。
        self._table_preview_cache = TablePreviewCache()
        # ★ 二维布局块（数学 / Mermaid 等）预览的节流缓存：键 → (上次源码, 渲染行)。
        #   排版成本随源码长度线性增长，逐帧重排会累计 O(n²)（见
        #   ``_throttle_preview``）。
        self._preview_throttle: dict = {}
        # ★ 段落/引用/告示预览的行级增量缓存（对齐代码块按行缓存策略）：
        #   未变化的历史行渲染结果跨帧复用，仅渲染新增/变化的行。按块类型
        #   分实例（同一帧预览可能同时含段落与引用 token，共用实例会互相
        #   重置缓存）。
        self._line_preview_caches: dict = {}
        # ★ 段落行边界「未闭合行内定界符」增量跟踪器（见 _line_delims）：
        #   判定段落哪些完整行可安全逐行渲染，避免长段落每帧整段重解析。
        self._para_boundary = ParagraphBoundaryScanner()
        self._lines: list[AnsiLine] = []
        self._closed = False
        self._width = width
        # 当前未闭合代码块已提交（分段刷出）的代码行数——预览据此跳过，
        # 避免与 committed 行重复显示（见 ``_note_committed_code``）。
        self._committed_code_lines = 0
        # ★ 性能（超长活动行）：段落预览「窗口是否纯文本」的增量判定状态。
        #   ``_para_scan_text`` 为上次判定的未闭合段落文本（增量前缀比对基准）；
        #   ``_para_last_core`` / ``_para_last_url`` 分别是该文本中**最后一个
        #   核心格式触发字符 / 裸 URL 前缀起点**的下标（-1=无），由
        #   ``_note_paragraph_triggers`` 按 ``startswith`` 增量维护；
        #   ``_para_last_nl`` 为最后一个换行符下标（-1=无换行）——供
        #   ``_preview_src_lines`` 判定「窗口前是否还有历史行」时免 O(全文)
        #   反向扫描（超长单行段落的主要成本）。
        self._para_scan_text = ""
        self._para_last_core = -1
        self._para_last_url = -1
        self._para_last_nl = -1
        # 段落预览源行缓存（content → split 结果）：流式空转帧 / 活动行未换行
        # 时内容与上一帧相同，免每帧 ``split("\n")``（缓存列表跨帧只读）。
        self._preview_src_text: str | None = None
        self._preview_src_cache: list[str] = []
        self._preview_src_last_nl: int | None = -2
        # 「未显式提供 last_nl」的调用方（引用 / 容器 / 列表项块预览）的
        # 最后换行位置缓存：内容追加时按新增片段增量推进，避免超长单行块
        # 每帧 ``rfind`` 全文（见 ``_preview_src_lines``）。-2 = 未记录。
        self._preview_src_auto_nl: int = -2
        # 智能排版（typographer）触发位置：最后一个可能被 ``_preprocess_text``
        # 改写的起点下标（增量维护，供 ``_plain_active_window`` O(1) 判否）。
        self._para_last_typo = -1
        #: 上一次 ``_note_paragraph_triggers`` 是否判定为「同一段落的追加」
        #: （True）——供格式活动行预览的节流做跨段落安全判定（跨段落/解析器
        #: 重建缓冲时为 False，禁用节流，避免复用旧段落渲染行）。
        self._para_is_append = False
        # ★ 性能（格式活动行）：上一帧「完整单行 + 渲染结果」缓存。同一段落
        #   追加纯文本（增量中无任何行内触发字符）时，直接在上一帧结果尾部
        #   追加 Run，免整行重解析（见 ``_render_format_active_line``）。
        self._format_active_cache: tuple[str, list[AnsiLine]] | None = None
        # 容器块（告示）预览的子解析结果缓存（见 ``_preview_sub_parse``）。
        self._preview_sub_cache: dict = {}
        # 列表项内块级容器预览（内容行元组 → 渲染行 + 缓存键）。
        self._list_block_preview_key: tuple | None = None
        self._list_block_preview_rows: list[AnsiLine] = []
        # 预览截断提示行缓存（``dropped`` → AnsiLine；见 ``_omitted_line``）。
        self._omitted_cache: dict = {}
        # ★ 容器块（告示 / <details> / fenced div）预览**头行**对象缓存：
        #   头行只取决于静态参数（类型/标题/折叠态），修复前每帧调用
        #   ``render_admonition_head`` 等重建 → 行对象身份每帧变化，TUI 行级
        #   styled 缓存失效，且 ``_sanitize_lines`` 因首行未检查而退化为整表
        #   扫描。按参数缓存后行对象跨帧复用（只读，安全）。
        self._preview_head_cache: dict = {}
        # ★ 代码块预览「装饰行」对象缓存（lang/title/关闭围栏 → AnsiLine）：
        #   预览行对象跨帧稳定是 UI 行级 styled 缓存（``_preview_styled_cache``
        #   以行对象身份为键）命中的前提。修复前 ``_code_preview_output`` 每帧
        #   调用 ``render_fence_line`` / ``render_title_line`` /
        #   ``render_omitted_line`` / ``render_close_fence_line`` 新建行对象：
        #   UI 侧缓存键每帧不同 → 缓存条目持续增长并触发整体清空 → 历史代码
        #   行的 styled/wrap 缓存全部失效 → 长代码块流式每帧重做 O(预览行数)
        #   的样式转换与换行（200 行实测 ~15ms/帧）。装饰行内容只取决于
        #   lang/title/omitted，按值缓存后行对象跨帧复用（只读，安全）。
        self._preview_fence_cache: dict = {}
        self._preview_title_cache: dict = {}
        self._preview_close_fence: AnsiLine | None = None
        # 代码块预览输出列表缓存（结构未变帧复用，见 ``_code_preview_output``）。
        self._code_preview_version = 0
        self._code_preview_out_key: tuple | None = None
        self._code_preview_out: list[AnsiLine] | None = None

    def set_width(self, width: int) -> None:
        """更新终端宽度（TOC 边框 + 表格宽度自适应用）。"""
        self._width = width
        self._engine.set_width(width)
        self._preview_engine.set_width(width)
        # 列表项内块级容器预览缓存含宽度相关渲染（表格框线/代码换行），
        # 宽度变化时失效重算。
        self._list_block_preview_key = None

    def write(self, text: str) -> None:
        """流式写入内容块（解析 + 渲染 + 追加）。

        渲染已确定的 committed 行后刷新未闭合块预览（``_refresh_preview``）。
        """
        if self._closed or not text:
            return
        tokens = self._parser.feed(text)
        tokens = self._pipeline.process(tokens, self._ctx)
        for token in tokens:
            self._note_committed_code(token)
            if token.type is TokenType.TOC_MARKER:
                self._lines.extend(self._render_toc())
                continue
            self._lines.extend(self._engine.render(token))
        self._refresh_preview()

    def _note_committed_code(self, token) -> None:
        """跟踪当前未闭合代码块已提交（分段刷出）的代码行数。

        超长代码块超过 ``CodeBlockBatcher`` 缓冲上限时会被分段刷出，已刷出
        的行进入 committed 行；预览若仍从第 0 行整块重渲，会与 committed 行
        **重复显示**（同一批代码行出现两次）。记录已提交行数，供
        ``_render_code_preview`` 跳过——预览只呈现尚未提交的尾部。
        """
        if token.type is TokenType.CODE_BLOCK:
            if token.meta.get("closed", True):
                self._committed_code_lines = 0
            else:
                self._committed_code_lines += token.content.count("\n") + 1
        else:
            self._committed_code_lines = 0

    def _render_toc(self) -> list[AnsiLine]:
        """渲染 ``[TOC]`` 标记处的目录（当前已收集标题）。

        ★ 问题7（位置修复）：TOC 仅由文档中的 ``[TOC]`` 标记触发、在标记
        位置渲染；不再于 ``close()`` 时无条件追加到内容末尾（修复前每条
        subagent markdown / 历史回放消息末尾都会追加一个目录框，位置错误）。
        """
        toc = getattr(self._ctx, "toc", None)
        if not toc:
            return []
        from .toc import render_toc
        with use_render_context(self._ctx):
            return list(render_toc(toc, self._width))

    def _refresh_preview(self) -> None:
        """刷新未闭合块预览行（独立引擎 + 渲染状态回滚，互不污染）。

        解析器 ``peek_pending`` 返回当前未闭合状态的自包含 Token 序列；渲染为
        ``_preview_lines`` 供 UI 整体替换（块闭合后由 committed 行替换，预览清空）。

        ★ 增量渲染：代码块走 ``_render_code_preview``（按行高亮缓存）；段落/
        引用/告示走 ``LinePreviewCache``（按行前缀 + 头部滑窗复用）——均不整块
        重渲染，消除长块流式期间每帧 O(预览行数) 的重复开销。其余 token 由
        独立预览引擎渲染（引擎状态隔离，不污染主引擎）。

        ★ 渲染注册表回滚：预览与提交渲染共用 ``_ctx``，而预览会把**未完成行
        片段**当正文渲染——例如脚注定义行 ``[^a]: ...`` 尚未收尾时，其头部
        ``[^a]`` 被当作脚注引用渲染（``_emit_footnote`` 写 ``fn_order``），
        导致提交渲染的脚注编号顺序被临时状态污染（流式编号与一次性渲染
        不一致）。预览前后保存/恢复 ``fn_order``/``fn_map``，副作用不外泄。
        """
        ctx = self._ctx
        fn_order = getattr(ctx, "fn_order", None)
        fn_map = getattr(ctx, "fn_map", None)
        saved_order = list(fn_order) if fn_order is not None else None
        saved_map = dict(fn_map) if fn_map is not None else None
        try:
            with use_render_context(ctx):
                self._refresh_preview_impl()
        finally:
            if fn_order is not None and saved_order is not None:
                fn_order[:] = saved_order
            if fn_map is not None and saved_map is not None:
                fn_map.clear()
                fn_map.update(saved_map)

    def _refresh_preview_impl(self) -> None:
        try:
            # 列表项内的块级容器（收集中的缩进块）优先走专用预览：解析器
            # 状态机在收集期间不产出 pending token，若不做处理则「列表内
            # 代码块/引用/表格」在流式期间完全不可见（整块突发上屏）。
            if self._parser.list_block_active:
                lines = self._list_block_preview()
                # ★ 补分段空行：列表项内块级容器预览不走下方常规预览路径，
                #   文档在容器前挂起的空行仍停留在 ``TokenStreamOptimizer`` 中
                #   （列表项与容器间空行）——不自补则预览比提交少一行空行、
                #   提交瞬间跳变。空行复用只读单例对象（快照身份可命中）。
                try:
                    pending_blanks = self._pipeline.collect_pending_blanks()
                except Exception:
                    pending_blanks = []
                if lines and pending_blanks:
                    lines = (
                        [_PREVIEW_BLANK_LINE] * len(pending_blanks)
                        + list(lines)
                    )
                self._preview_lines = lines
                return
            ptokens = self._parser.peek_pending()
        except Exception:
            self._clear_preview()
            return
        if not ptokens:
            self._clear_preview()
            return
        # ★ 预览补分段空行：未闭合块预览不经过 pipeline，段落 / 块之间的
        #   空行仍停留在 ``TokenStreamOptimizer`` 中（等下一个实际 Token 才
        #   发射）——不自补则流式期间空行缺失、提交瞬间才出现（段落粘连 +
        #   视觉跳动）。
        try:
            pending_blanks = self._pipeline.collect_pending_blanks()
        except Exception:
            pending_blanks = []
        if pending_blanks:
            ptokens = pending_blanks + list(ptokens)
        eng = self._preview_engine
        eng.reset()
        # ★ 预览渲染异常隔离：未闭合块预览是「额外显示」，其渲染失败**不得**
        #   中断 ``write``（committed 行已产出并进入缓冲，异常向上传播会被
        #   TUI 命令层捕获吞掉 → 本 chunk 的已渲染内容整段丢失）。异常时清空
        #   预览（未闭合块本期不显示），下一帧重新尝试。
        try:
            # 常见路径：单一预览 token → 直接采用其输出列表（免一次 O(行数) 复制）
            if len(ptokens) == 1:
                self._preview_lines = self._render_preview_token(ptokens[0], eng)
                return
            lines: list[AnsiLine] = []
            for tok in ptokens:
                lines.extend(self._render_preview_token(tok, eng))
            self._preview_lines = lines
        except Exception:
            import logging as _logging

            _logging.getLogger(__name__).debug(
                "预览渲染异常（清空预览，不影响 committed 行）", exc_info=True
            )
            self._clear_preview()

    def _list_block_preview(self) -> list[AnsiLine]:
        """列表项内块级容器（收集中的缩进块）的流式预览行。

        解析器在收集列表项内块级容器期间处于 NORMAL 状态且无 pending Token
        ——若不做处理，列表内的代码块/引用/表格在整块结束前不可见。此处把
        已收集行（+ 未换行活动行）交给临时子解析器，取其「未闭合预览 Token」
        （或完整 token），经独立管线合并（``CodeBlockBatcher`` 等）后渲染。

        性能：以「已收集行元组」为缓存键——内容未变化的帧（高频空转）零开销；
        追加行时重算一次（与告示正文块级预览同一策略）。
        """
        p = self._parser
        body = list(p._list_block_lines)
        tail = p._peek_incomplete_tail()
        if tail:
            # ★ 活动行取自原始行（带列表内容列缩进）——先按收集路径同一口径
            #   剥离列表块缩进，否则与统一施加的列表前缀叠加（``   x`` 渲染
            #   成 6 空格缩进，与已换行行不一致）。
            tail_indent = p._leading_indent_cols(tail)
            pad = min(int(getattr(p, "_list_block_indent", 0) or 0),
                      tail_indent)
            if pad > 0:
                tail = tail[pad:]
            body.append(tail)
        while body and not body[-1].strip():
            body.pop()
        if not body:
            return []
        # 预览行数上限（与解析器 ``_PREVIEW_MAX_LINES`` 同量级）：超长列表内
        # 代码块只预览「首个非空行 + 尾部」——每帧子解析成本有界（提交仍完整）。
        total = len(p._list_block_lines) + (1 if tail else 0)
        limit = 200
        dropped = 0
        if len(body) > limit:
            head = next((ln for ln in body if ln.strip()), "")
            keep = max(1, limit - 1)
            body = ([head] if head else []) + body[-keep:]
            dropped = max(0, total - len(body))
        # ★ 节流（见 ``_render_container_preview``）：列表项内块级容器预览每帧
        #   重子解析 + 渲染整段正文，成本随行数增长 → 累计 O(n²)（800 行列表内
        #   代码块实测 1.3s）。按「已收集行数（单调递增）」节流：短块逐帧实时；
        #   长块按 ``行数//8`` 推进（刷新次数 ~O(log n)，总成本与长度线性）。
        cached = self._list_block_throttle_lookup(body, total)
        if cached is not None:
            return cached
        key = tuple(body)
        if key == self._list_block_preview_key:
            return self._list_block_preview_rows
        tokens = self._parse_list_block_preview(body)
        rows: list[AnsiLine] = []
        eng = self._preview_engine
        eng.reset()
        # 外层容器前缀（引用 → 列表；外 → 内）——子解析器 token 自身的
        # ``prefix_stack``（内层引用/嵌套列表）接在其后。
        outer_stack: list = []
        bq = self._list_block_bq_depth()
        if bq > 0:
            outer_stack.append(("bq", bq))
        depth, mw = self._list_block_prefix_meta()
        outer_stack.append(("list", depth, mw))
        with use_render_context(self._ctx):
            for tok in tokens:
                # 旧前缀元数据清空（前缀统一由容器栈施加，避免双重叠加）
                tok.meta.pop("list_indent", None)
                tok.meta.pop("list_depth", None)
                tok.meta.pop("list_marker_width", None)
                tok.meta.pop("bq_depth", None)
                stack = tok.meta.get("prefix_stack")
                stack = list(stack) if isinstance(stack, (list, tuple)) else []
                tok.meta["prefix_stack"] = outer_stack + stack
                tok.meta.setdefault("preview", True)
                token_rows = self._render_preview_token(
                    tok, eng, apply_prefix=False)
                rows.extend(apply_prefix_stack(
                    token_rows, tok.meta["prefix_stack"]))
        if dropped and rows:
            # 截断提示行（与代码块/表格预览同一真源）：插在首行之后，
            # 与正文同样施加外层容器前缀（否则列表项内预览的提示行顶格）。
            from .code import render_omitted_line
            omitted_row = render_omitted_line(dropped)
            prefixed = apply_prefix_stack([omitted_row], outer_stack)
            rows.insert(1, prefixed[0])
        self._list_block_preview_key = key
        self._list_block_preview_rows = rows
        self._preview_throttle[_LIST_BLOCK_THROTTLE_KEY] = (
            list(body), total, rows, len(body[-1]) if body else 0)
        return rows

    def _list_block_throttle_lookup(self, body: list, total: int) -> list | None:
        """列表项内块级容器预览的节流命中查询（见 ``_list_block_preview``）。

        与 ``_throttle_container_preview`` 同族：``total``（已收集行数）单调
        递增；短块（< ``_CONTAINER_PREVIEW_FULL_LINES``）逐帧实时（``delta==0``
        要求正文完全一致）；长块 ``delta==0``（仅活动行增长）按活动行字符
        增长节流，增量达 ``total//8`` 行且首行未变时复用。返回命中行；否则
        返回 ``None``（调用方重渲染）。
        """
        state = self._preview_throttle.get(_LIST_BLOCK_THROTTLE_KEY)
        if state is None or len(state) != 4:
            return None
        prev_body, prev_total, rows, prev_tail_len = state
        delta = total - prev_total
        if delta < 0:
            return None
        tail_len = len(body[-1]) if body else 0
        if delta == 0:
            if prev_total >= _CONTAINER_PREVIEW_FULL_LINES:
                step = max(1, prev_total // 8)
                return rows if tail_len - prev_tail_len < step else None
            return rows if list(body) == prev_body else None
        step = (1 if prev_total < _CONTAINER_PREVIEW_FULL_LINES
                else max(1, prev_total // 8))
        if delta < step and body and prev_body and body[0] == prev_body[0]:
            return rows
        return None

    def _list_block_prefix_meta(self) -> tuple[int, int]:
        """当前列表项的 ``(嵌套层级, 标记宽度)``（内容列前缀用）。

        层级取解析器当前列表缩进栈深度（与 LIST_ITEM token 的 ``depth`` 同源）；
        标记宽度取最近一次列表项的标记宽度（无序 2、``12. `` 为 4）。
        """
        p = self._parser
        depth = max(1, len(getattr(p, "_list_indents", ()) or ()))
        try:
            mw = max(1, int(getattr(p, "_last_list_marker_width", 2) or 2))
        except (TypeError, ValueError):
            mw = 2
        return (depth, mw)

    def _list_block_bq_depth(self) -> int:
        """当前引用块嵌套深度（0 = 不在引用内；列表项块预览补前缀用）。"""
        return self._parser.bq_depth

    def _parse_list_block_preview(self, body: list[str]):
        """子解析列表项内块级内容 → 预览 Token 序列（独立管线合并）。"""
        from src.renderer.recursive_parser import RecursiveDescentParser
        from src.renderer.pipeline import TokenPipeline
        from src.renderer.extensions import (
            builtin_filter_factories, filter_factories,
        )

        sub = RecursiveDescentParser(ctx=self._ctx)
        committed = sub.feed("\n".join(body) + "\n")
        pending = sub.peek_pending()
        # ★ 已确定 Token + 未闭合预览 Token **同时渲染**：修复前只要 pending
        #   非空就丢弃 committed——列表项内「已闭合的代码块/表格 + 随后仍
        #   未闭合的引用」会整段预览不可见（流式期间突然上屏）。
        tokens = list(committed)
        if pending:
            # ★ 去重：未闭合代码块在 ``committed`` 中以行级 Token
            #   （``CODE_FENCE_OPEN`` + ``CODE_LINE``）出现，``peek_pending``
            #   又把同一块整体作为预览 ``CODE_BLOCK`` 返回——两者同时渲染会
            #   把整块代码预览两遍（`` ```js`` / 行 / `` ```js`` / 行）。
            #   pending 含未闭合 CODE_BLOCK 时，从 committed 尾部剔除同一
            #   未闭合块的行级 Token（已闭合块以 CODE_FENCE_CLOSE 结尾，
            #   不会被误删）。
            if any(t.type is TokenType.CODE_BLOCK
                   and not t.meta.get("closed", True) for t in pending):
                while tokens and tokens[-1].type in (
                        TokenType.CODE_LINE, TokenType.CODE_FENCE_OPEN):
                    tokens.pop()
            tokens.extend(pending)
        elif not tokens:
            tokens = sub.flush()
        if not tokens:
            tokens = sub.flush()
        # ``peek_pending`` 产出的预览 Token 不经解析器的 ``_mark_bq_depth``
        # ——引用内未闭合表格/代码块补引用深度（渲染层前缀用）。
        bq_depth = sub.bq_depth
        if bq_depth > 0:
            for tok in tokens:
                if tok.type in _BQ_PREFIXED_TOKEN_TYPES:
                    continue
                meta = tok.meta
                if meta is None or "bq_depth" in meta:
                    continue
                meta["bq_depth"] = bq_depth
                stack = meta.get("prefix_stack")
                stack = list(stack) if isinstance(stack, (list, tuple)) else []
                if not any(
                        isinstance(item, (list, tuple)) and item
                        and item[0] == "bq" for item in stack):
                    stack.insert(0, ("bq", bq_depth))
                meta["prefix_stack"] = stack
        pipeline = TokenPipeline()
        for factory in builtin_filter_factories():
            try:
                pipeline.add_filter(factory())
            except Exception:
                continue
        for factory in filter_factories():
            try:
                pipeline.add_filter(factory())
            except Exception:
                continue
        return pipeline.process(tokens, self._ctx)

    def _render_preview_token(self, tok, eng, apply_prefix: bool = True) -> list[AnsiLine]:
        """渲染单个预览 token（增量分派；非增量类型走预览引擎）。

        ``apply_prefix=False`` 供**已自行统一补前缀**的调用方使用
        （``_list_block_preview`` 对整批行补列表/引用前缀）——避免重复叠加。

        ★ 前缀注入（修复预览缺前缀）：特化增量路径（代码块 / 表格 / 公式 /
        段落…）不经 ``AnsiRenderEngine.render``，此处统一经
        ``apply_token_prefixes`` 补「列表项内容缩进 / 引用块 ``│ `` 前缀」——
        修复前引用块内的未闭合代码块/表格/公式在流式期间没有 ``│ `` 前缀
        （显示成顶层块），块闭合瞬间才补上、视觉跳变。``eng.render`` 路径
        自带前缀（同一真源），不重复施加。
        """
        method_name = None
        if apply_prefix:
            # 预览 token 的引用深度兜底（``peek_pending`` 不经 ``_mark_bq_depth``）
            self._ensure_preview_depth(tok)
        if tok.type is TokenType.TOC_MARKER:
            # [TOC] 标记的活动行 / 未闭合预览：在标记位置渲染当前已收集目录
            # （与提交路径 ``write`` 的 TOC_MARKER 处理同源；修复前活动行
            # 显示字面 ``[TOC]``、提交瞬间变目录框）。
            lines = self._render_toc()
            if apply_prefix:
                lines = apply_token_prefixes(lines, tok)
            return lines
        if tok.meta.get("preview"):
            method_name = _PREVIEW_SPECIAL_METHODS.get(tok.type)
            if method_name is None and tok.type is TokenType.HTML_BLOCK_LINE:
                tok = self._window_html_line_token(tok)
        if method_name is None:
            # 非特化路径：``eng.render`` 已施加前缀（apply_token_prefixes）
            return eng.render(tok, apply_prefix=apply_prefix)
        lines = getattr(self, method_name)(tok)
        if apply_prefix:
            lines = apply_token_prefixes(lines, tok)
        return lines

    def _ensure_preview_depth(self, tok) -> None:
        """给预览 token 兜底补引用块深度 ``bq_depth``（``│ `` 前缀用）。

        ``peek_pending`` 产出的预览 token 不经解析器的 ``_mark_bq_depth``——
        引用块内**未闭合**的代码块 / 表格 / 公式在流式期间缺 ``│ `` 前缀
        （显示成顶层块），块闭合瞬间才补上、视觉跳变。此处按解析器当前
        引用深度兜底（预览只在未闭合状态下渲染，深度即 token 所属内容深度）；
        自带引用前缀的行级 Token（``BLOCKQUOTE_*``）不处理，避免重复。
        """
        meta = getattr(tok, "meta", None)
        if not meta or "bq_depth" in meta:
            return
        if tok.type in _BQ_PREFIXED_TOKEN_TYPES:
            return
        try:
            depth = int(getattr(self._parser, "bq_depth", 0) or 0)
        except (TypeError, ValueError):
            return
        if depth > 0:
            meta["bq_depth"] = depth

    @staticmethod
    def _window_html_line_token(tok):
        """HTML 块活动行预览的窗口化（超长时只保留尾部）。

        HTML 行的行内解析成本与行长成正比，流式期间活动行每帧解析 → 累计
        O(n²)（40k 字符单行 HTML 块实测 ~1s；长 base64/长文本行更明显）。
        与段落活动行同一口径取尾部窗口（提交路径不受影响，仍渲染完整行）。
        """
        text = tok.content or ""
        limit = _PREVIEW_MAX_LINE_CHARS
        if limit <= 0 or len(text) <= limit:
            return tok
        return Token(tok.type, text[-limit:], dict(tok.meta))

    def _clear_preview(self) -> None:
        """清空预览行与所有增量缓存（块闭合/预览为空时）。"""
        self._preview_lines = []
        self._reset_code_preview_cache()
        self._table_preview_cache.reset()
        self._para_boundary.reset()
        self._list_block_preview_key = None
        self._list_block_preview_rows = []
        self._preview_throttle.clear()
        # 段落切换：重置活动行触发位置增量状态（下次全量重扫；不重置亦正确，
        # 但可省一次长字符串前缀比较）。
        self._para_scan_text = ""
        self._para_last_core = -1
        self._para_last_url = -1
        self._para_last_nl = -1
        self._para_last_typo = -1
        self._para_is_append = False
        self._format_active_cache = None
        # 段落源行缓存（内容已切换，避免跨段落复用旧切分结果）
        self._preview_src_text = None
        self._preview_src_cache = []
        self._preview_src_last_nl = -2
        self._preview_src_auto_nl = -2
        for cache in self._line_preview_caches.values():
            cache.reset()

    def _line_cache(self, kind: str) -> LinePreviewCache:
        """取（或建）指定块类型的行级预览缓存（key 固定，不累积）。"""
        cache = self._line_preview_caches.get(kind)
        if cache is None:
            cache = LinePreviewCache()
            self._line_preview_caches[kind] = cache
        return cache

    @staticmethod
    def _window_preview_line(line: str) -> str:
        """活动行尾部窗口化（超长时只保留尾部，封顶单帧渲染成本）。"""
        limit = _PREVIEW_MAX_LINE_CHARS
        if limit > 0 and len(line) > limit:
            return line[-limit:]
        return line

    def _auto_last_nl(self, content: str, prev_text: str | None) -> int:
        """未显式提供 ``last_nl`` 时的最后换行位置（带增量推进）。

        引用 / 容器 / 列表项块预览调用 ``_preview_src_lines`` 时不传
        ``last_nl``——修复前超长单行块每帧对全文 ``rfind("\\n")``（O(全文)）。
        本方法在「内容以上次文本为前缀」时按新增片段增量推进缓存（回看上限
        64K 字符，避免前缀比较本身退化为 O(全文)）；否则回退一次 ``rfind``。

        返回 ``-1`` 表示全文无换行。缓存与 ``_preview_src_text`` 同步失效
        （``_clear_preview`` 重置）。
        """
        cached = self._preview_src_auto_nl
        if content is prev_text and cached != -2:
            return cached
        if (prev_text is not None and cached != -2
                and len(prev_text) <= 65536
                and len(content) >= len(prev_text)
                and content.startswith(prev_text)):
            delta = content[len(prev_text):]
            nl = len(prev_text) + delta.rfind("\n") if "\n" in delta else cached
            self._preview_src_auto_nl = nl
            return nl
        nl = content.rfind("\n")
        self._preview_src_auto_nl = nl
        return nl

    def _preview_src_lines(self, content: str, last_nl: int | None = None) -> list[str]:
        """预览源行：仅对**活动行**（最后一行）做尾部窗口化。

        历史行经 ``LinePreviewCache`` 前缀复用只渲染一次，无需窗口；活动行
        每次 write 变化，窗口化把单帧成本封顶（超长无换行行不再逐字符重解析）。

        ★ 超长内容 O(窗口) 化：修复前对整段 ``content.split("\\n")``——每帧
        复制整段（超长活动行 200k 字符时单帧 ~0.06ms、且随行增长线性上升）。
        现在只在**尾部窗口**内定位换行，历史行部分按需切分：单行超长内容
        直接返回窗口切片（O(窗口)），不再全文复制。

        ``last_nl``：已知的「全文最后一个换行符下标」（-1=无换行），由
        ``_note_paragraph_triggers`` 增量维护。提供时用它替代
        ``content.rfind("\\n", 0, len-limit)`` 的 O(全文) 反向扫描（超长单行
        段落的每帧主要成本）；``None`` 时回退反向扫描（通用调用方）。
        """
        if not content:
            return []
        prev_text = self._preview_src_text
        limit = _PREVIEW_MAX_LINE_CHARS
        if last_nl is None:
            last_nl = self._auto_last_nl(content, prev_text)
        if last_nl == self._preview_src_last_nl and content is prev_text:
            return self._preview_src_cache
        if (last_nl == self._preview_src_last_nl and prev_text is not None
                and len(content) == len(prev_text)
                and (limit <= 0 or len(content) <= limit)
                and content == prev_text):
            # 流式空转帧：解析器每帧新建内容相同的字符串 → 复用上次切分结果
            # （等价内容，免重复 split 与列表分配）。★ 超长内容（> 窗口上限）
            # 不做全串等值比较：memcmp 虽快但仍随长度线性，而窗口切分本身
            # 已是 O(窗口)，比较没有收益。
            return self._preview_src_cache
        # ★ 增量切分（性能）：内容以上次为前缀且两者都在窗口上限内时，只需
        #   split 新增片段并拼到上次最后一行——修复前每帧对整段内容
        #   ``content.split("\n")``（长引用/容器正文流式累计 O(n²)）。
        #   ★ 窗口上限判断**先于**前缀比较：超长内容的前缀比较是 O(全文)，
        #   修复前 and 顺序使超长内容每帧仍做一次全文 ``startswith``。
        if (prev_text is not None and len(content) > len(prev_text)
                and (limit <= 0 or len(content) <= limit)
                and content.startswith(prev_text)):
            delta = content[len(prev_text):]
            parts = delta.split("\n")
            lines = list(self._preview_src_cache)
            if lines:
                lines[-1] = lines[-1] + parts[0]
                lines.extend(parts[1:])
            else:
                lines = parts
            self._preview_src_text = content
            self._preview_src_cache = lines
            self._preview_src_last_nl = last_nl
            self._preview_src_auto_nl = last_nl
            return lines
        if limit <= 0 or len(content) <= limit:
            # 短内容：整体切分（最后一行本来就 <= 窗口上限）
            lines = content.split("\n")
        else:
            # 超长内容：窗口内定位最后一个换行，窗口之前的内容按需切分
            window = content[-limit:]
            nl = window.rfind("\n")
            if nl < 0:
                # 窗口内无换行 → 最后一行长度超过窗口上限，窗口即活动行尾部
                # （历史行仅在窗口前存在换行时才有）
                if last_nl is not None:
                    prev_nl = last_nl if last_nl < len(content) - limit else -1
                else:
                    prev_nl = content.rfind("\n", 0, len(content) - limit)
                if prev_nl < 0:
                    lines = [window]
                else:
                    parts = content[:prev_nl].split("\n")
                    parts.append(window)
                    lines = parts
            else:
                head = content[:len(content) - limit + nl]
                parts = head.split("\n")
                parts.append(window[nl + 1:])
                lines = parts
        self._preview_src_text = content
        self._preview_src_cache = lines
        self._preview_src_last_nl = last_nl
        self._preview_src_auto_nl = last_nl
        return lines

    def _render_paragraph_preview(self, token) -> list[AnsiLine]:
        """段落预览：稳定前缀逐行增量渲染，仅未闭合尾部整段解析。

        ``ParagraphBoundaryScanner`` 增量判定「行边界处无未闭合行内定界符」
        的完整行数 ``cut``：前 ``cut`` 行逐行解析与整段解析等价 → 走行级增量
        缓存；第 ``cut`` 行起（存在跨软换行标记）整段解析，与提交路径
        （``render_paragraph``）语义一致，消除「预览泄漏 → 提交配对」跳变。

        ★ 性能：修复前多行段落只要含任一「行内标记起始字符」就整段解析，
        长段落流式每帧 O(整段) 重解析（累计 O(n²)）。现常见段落（行内标记均
        行内闭合）只增量渲染新增行。

        ★ 性能（超长单行活动行）：单行段落（无 ``\n``）走
        ``_render_paragraph_lines`` → ``render_paragraph_line`` →
        ``render_inline``，后者即使对**纯文本**也要扫描查找触发字符。现先经
        ``_plain_active_window``（增量维护的触发位置，与 ``render_inline`` 快
        路径判否同一口径）判定窗口是否为纯文本——是则直接等价构造单 Run 行
        （``_plain_paragraph_line``），跳过解析器往返。
        """
        from . import blocks as _blocks
        content = token.content or ""
        self._note_paragraph_triggers(content)
        src = self._preview_src_lines(content, last_nl=self._para_last_nl)
        if len(src) <= 1:
            # 单行段落无跨行配对 → 直接行级渲染
            if src and self._plain_active_window(content):
                rows = [_plain_paragraph_line(src[0])]
            elif src and self._window_has_core_markup(content):
                # 窗口内确有行内标记 → 格式活动行（尾部窗口 + 帧成本节流）
                rows = self._render_format_active_line(src[0], len(content))
            elif src:
                # 无行内标记（仅智能排版触发，或纯文本快路径被外部关闭）→
                # 原生逐行渲染（保持「快路径开/关预览等价」契约）
                rows = self._render_paragraph_lines([src[0]])
            else:
                rows = self._render_paragraph_lines(src)
        else:
            cut = min(self._para_boundary.stable_line_count(content),
                      len(src) - 1)
            if cut <= 0:
                # 首行即存在未闭合标记 → 整段解析
                rows = self._render_paragraph_whole(src)
            elif cut >= len(src) - 1:
                # 仅最后一行（活动行）尚未确定：逐行渲染即整段语义
                rows = self._render_paragraph_lines(src)
            else:
                head_rows = self._render_paragraph_lines(src[:cut])
                tail = src[cut:]
                if len(tail) == 1:
                    tail_rows = _blocks.render_paragraph_lines(tail[0])
                else:
                    tail_rows = self._render_paragraph_tail(tail)
                rows = head_rows + tail_rows
        dropped = int(token.meta.get("preview_dropped", 0) or 0)
        if dropped:
            return [self._omitted_line(dropped)] + rows
        return rows

    def _render_paragraph_lines(self, src: list[str]) -> list[AnsiLine]:
        """逐行渲染段落源行（行级增量缓存，跨帧复用未变化行）。

        单行源文本可产出多行（行内二维公式），缓存按源行记录产出行数。
        """
        from . import blocks as _blocks
        return self._line_cache("paragraph").render(
            ("paragraph",), src,
            lambda text: _blocks.render_paragraph_lines(text),
        )

    def _render_paragraph_whole(self, src: list[str]) -> list[AnsiLine]:
        """整段解析段落预览（首行即存在跨软换行未闭合标记时）。

        行级增量缓存要求每个完整行在行边界处行内闭合；``**粗体`` / `` `code``
        这类标记从首行延续到段尾时，整段必须作为连续文本解析（与提交路径
        ``render_paragraph`` 一致）。该路径无法按行复用——每帧重解析整段会随
        段落长度累计 O(n²)（200 行 × 每行裸 URL 实测每帧 ~4ms、数秒累计），
        故经 ``_throttle_paragraph_whole`` 按源码增长节流（刷新次数 ~O(log n)）。
        """
        from . import blocks as _blocks
        return self._throttle_paragraph_whole(
            ("paragraph-whole",), src,
            lambda: _blocks.render_paragraph(
                Token(TokenType.PARAGRAPH, "\n".join(src))),
        )

    def _render_paragraph_tail(self, tail: list[str]) -> list[AnsiLine]:
        """段落尾部（自首个未闭合行起）整段解析预览（同样按增长节流）。

        稳定头部（``cut`` 行之前）已走行级缓存；未闭合标记之后的尾部仍须整段
        解析——长尾部逐帧重解析同样累计 O(n²)。
        """
        from . import blocks as _blocks
        return self._throttle_paragraph_whole(
            ("paragraph-tail",), tail,
            lambda: _blocks.render_paragraph(
                Token(TokenType.PARAGRAPH, "\n".join(tail))),
        )

    def _throttle_paragraph_whole(self, key, src: list[str],
                                  render) -> list[AnsiLine]:
        """整段解析的帧成本节流（同一段落纯追加时复用上一帧结果）。

        判定条件（全部成立才复用）：

          - 源码字符数 ≥ ``_PARAGRAPH_WHOLE_MIN_CHARS``（短段落逐帧实时——
            整段解析成本可忽略，保持「预览与提交一致」的既有契约）；
          - 上一帧有同键结果，且本帧源行列表以上一帧为**纯追加**（历史行
            逐行相同、上一帧活动行是本帧对应行的前缀；预览滑窗 / 段落切换 /
            内容回退一律重渲染——同时消除跨段落误复用风险）；
          - 新增文本不改变已渲染行的解析结果：无可能跨行 / 补全前文的触发
            字符（``*`` / ``]`` / ``<`` / ``&`` / 反引号等），上一帧尾部无
            可被补全的未闭合结构（``[`` / ``<`` / ``&`` / 反斜杠）。裸 URL
            前缀 / emoji 短代码只影响活动行自身（节流允许其滞后；达到步长
            或段落闭合时刷新），故不参与判定；
          - 源码字符增长未达步长 ``clamp(上次字符数 // 16, 64, 512)``。

        刷新次数随源码增长按几何级数减少（~O(log n)），总渲染成本与源码长度
        线性；提交路径不受影响（块闭合时完整渲染 committed 行）。
        """
        n = 0
        for line in src:
            n += len(line) + 1
        state = self._preview_throttle.get(key)
        if state is not None and n >= _PARAGRAPH_WHOLE_MIN_CHARS:
            prev_n, prev_src, rows = state
            m = len(prev_src)
            # 纯追加判定：上一帧的完整行（除活动行外）与历史行逐行相同，
            # 且上一帧活动行是本帧对应行的前缀（活动行每帧增长；行数可能
            # 不变或增加一行）。
            if (m <= len(src)
                    and src[:m - 1] == prev_src[:m - 1]
                    and src[m - 1].startswith(prev_src[m - 1])):
                delta = src[m - 1][len(prev_src[m - 1]):]
                if m < len(src):
                    delta = delta + "\n" + "\n".join(src[m:])
                step = prev_n // _PARAGRAPH_WHOLE_STEP_DIV
                if step < _PARAGRAPH_WHOLE_STEP_MIN:
                    step = _PARAGRAPH_WHOLE_STEP_MIN
                elif step > _PARAGRAPH_WHOLE_STEP_MAX:
                    step = _PARAGRAPH_WHOLE_STEP_MAX
                if (n - prev_n < step
                        and _whole_delta_keeps_rendered_rows(
                            _tail_text_window(prev_src), delta)):
                    return rows
        rows = render()
        self._preview_throttle[key] = (n, list(src), rows)
        return rows

    def _render_format_active_line(self, line: str, full_len: int | None = None) -> list[AnsiLine]:
        """含行内格式的单行活动行预览（尾部窗口 + 帧成本节流）。

        仅由 ``_render_paragraph_preview`` 在「窗口内确有行内标记」
        （``_window_has_core_markup``）时调用；纯文本走单 Run 快路径或原生逐行
        渲染，不进入本方法。

        行内解析成本与行长成正比，活动行每次 ``write`` 都变化——每帧重解析
        整行累计 O(n²)（22500 字符格式密集段落实测 30s）。策略：

        - 长度 ≤ ``_FORMAT_ACTIVE_FULL_LIMIT``：整行渲染并**逐帧实时刷新**
          （成本可忽略，保证常见段落的流式观感）；
        - 更长：只渲染尾部 ``_FORMAT_ACTIVE_MAX_CHARS`` 窗口，并按
          ``max(64, 上次长度 // 8)`` 节流刷新（刷新次数 ~O(log n)）。

        节流仅在 ``_note_paragraph_triggers`` 判定为「同一段落追加」
        （``_para_is_append``）时生效——跨段落 / 解析器重建缓冲时禁用，避免
        复用上一段落的渲染行。提交路径不受影响（块闭合走完整渲染）。

        ★ 窗口化活动行（``full_len > _FORMAT_ACTIVE_MAX_CHARS``）按**全文
        长度**节流（窗口长度恒定，不能以窗口长度作为增长基准）：修复前按
        窗口长度节流会永远判定「未增长」，超长格式行超过窗口后预览**永久
        冻结**（最新内容要等块闭合才出现）。步长 ``clamp(全文长度//8, 64,
        256)``——滞后不超过 256 字符，刷新次数 ~O(log n)，长行流式总成本与
        长度线性（每次只渲染 4096 字符窗口）。
        """
        n = len(line)
        limit = _FORMAT_ACTIVE_MAX_CHARS
        full_len = n if full_len is None else full_len
        windowed = full_len > limit
        window = line[-limit:] if limit > 0 and n > limit else line
        key = ("paragraph-format",)
        if windowed:
            state = self._preview_throttle.get(key) if self._para_is_append else None
            if state is not None:
                prev_full, rows = state
                # 仅当上一次也是窗口化（prev_full > 窗口上限）时才可复用：
                # 从「整行渲染」切换到窗口化时两者内容基准不同（整行 vs
                # 尾部窗口），复用会显示窗口之外的开头内容。
                if prev_full > limit and full_len >= prev_full:
                    step = prev_full // 8
                    if step < 64:
                        step = 64
                    elif step > 256:
                        step = 256
                    if full_len - prev_full < step:
                        return rows
            rows = self._render_paragraph_lines([window])
            self._format_active_cache = None
            self._preview_throttle[key] = (full_len, rows)
            return rows
        # ★ 增量快路径：同一段落追加「纯文本」时复用上一帧渲染结果，免整行
        #   重解析（英文段落每帧只多一个单词/字母，格式解析成本与行长成正比
        #   → 累计 O(n²)）。判定见 ``_delta_can_append_plain``（任何可能改变
        #   行内解析的字符都回退整行重渲染，产出与常规路径严格一致）。
        cache = self._format_active_cache
        if (cache is not None and self._para_is_append
                and n <= limit and n > len(cache[0])):
            prev_line, prev_rows = cache
            if len(prev_rows) == 1 and line.startswith(prev_line):
                delta = line[len(prev_line):]
                if _delta_can_append_plain(prev_line, delta):
                    row = prev_rows[0].clone()
                    # 段落基础样式恒为空样式（``render_paragraph_lines`` 无
                    # base → ``inline_lines`` 用 ``Style()``）；与常规渲染
                    # 产出的纯文本 Run 样式一致，相邻同样式段会自动合并。
                    row.append(delta, _EMPTY_STYLE)
                    rows = [row]
                    self._format_active_cache = (line, rows)
                    self._preview_throttle[key] = (n, rows)
                    return rows
        state = self._preview_throttle.get(key) if self._para_is_append else None
        if state is not None:
            prev_len, rows = state
            if n >= prev_len:
                step = (1 if prev_len < _FORMAT_ACTIVE_FULL_LIMIT
                        else max(64, prev_len // 8))
                if n - prev_len < step:
                    return rows
        rows = self._render_paragraph_lines([window])
        # 缓存仅覆盖「完整单行且单行产出」形态（行内二维公式不缓存——尾部
        # 追加无法定位到基线行）。
        if len(rows) == 1:
            self._format_active_cache = (line, rows)
        else:
            self._format_active_cache = None
        self._preview_throttle[key] = (n, rows)
        return rows

    def _note_paragraph_triggers(self, content: str) -> None:
        """增量维护「未闭合段落文本中最后一个行内触发位置」（核心字符 / URL 前缀）。

        流式只追加：``content`` 以上次文本为前缀时，核心触发字符只需扫描新增
        ``delta``；裸 URL 前缀另向前回看 ``_TRIGGER_LOOKBACK`` 个字符（覆盖
        ``ht`` + ``tp://x`` 这类跨增量边界的形态）。前缀关系不成立（解析器
        重建缓冲 / 段落切换）时全量重扫。状态供 ``_plain_active_window`` O(1)
        判定「活动行窗口是否纯文本」——口径与 ``render_inline`` 的快路径判否
        （``inline_parser.text_has_inline_markup``）一致。

        ★ 性能（超长活动行）：判定「是否追加」只用**窗口相邻区域**（≤ 窗口
        长度 ``_PREVIEW_MAX_LINE_CHARS``）比对，而非整段前缀
        ``content.startswith(prev)``——后者在超长单行段落（200k~800k 字符）
        下每帧 O(len(prev))，流式累计 O(n²)（400k 单行实测 4.2s、800k 22s）。
        窗口内触发位置由本方法增量维护，窗口区域一致即保证
        ``_plain_active_window`` 判定正确（提交路径不受影响）。
        """
        prev = self._para_scan_text
        if content is prev:
            self._para_is_append = True
            return
        prev_len = len(prev)
        if prev_len and len(content) >= prev_len:
            check = _PREVIEW_MAX_LINE_CHARS
            if check > prev_len:
                check = prev_len
            if content[prev_len - check:prev_len] == prev[prev_len - check:]:
                if len(content) == prev_len:
                    return
                delta = content[prev_len:]
                idx = _last_core_trigger_pos(delta)
                if idx >= 0:
                    self._para_last_core = prev_len + idx
                # 最后一个换行（供 ``_preview_src_lines`` 免全量反向扫描）：仅当
                # 增量含换行时更新（``rfind`` 只扫增量）。
                nl = delta.rfind("\n")
                if nl >= 0:
                    self._para_last_nl = prev_len + nl
                # 裸 URL 前缀：回看窗口可能让「起点在旧文本、后缀在新文本」的
                # 前缀被识别（回看长度 >= 最长前缀长度）。
                back = _TRIGGER_LOOKBACK if prev_len > _TRIGGER_LOOKBACK else prev_len
                start = prev_len - back
                probe = content[start:]
                idx = _last_url_prefix_pos(probe)
                if idx >= 0:
                    self._para_last_url = start + idx
                # 智能排版触发位置（增量：只扫「回看 + 新增」小窗口，覆盖跨
                # 增量边界的 pattern，如 ``-`` + ``-``）。回看窗口会让新值可能
                # 小于旧值——仅在更大时更新（保持「最后一个触发位置」语义且
                # 偏保守，避免把仍含触发的窗口误判为纯文本）。
                tstart = prev_len - _TYPO_LOOKBACK
                if tstart < 0:
                    tstart = 0
                tidx = _last_typo_pos(content[tstart:])
                if tidx >= 0 and tstart + tidx > self._para_last_typo:
                    self._para_last_typo = tstart + tidx
                self._para_scan_text = content
                self._para_is_append = True
                return
        # ★ 非追加（段落切换 / 预览尾部滑窗）：只扫描「活动行尾部窗口」的
        #   触发位置，不再对整段重扫。长段落流式期间解析器把预览截断为最近
        #   ``_PREVIEW_MAX_LINES`` 行（尾部滑窗），源文本与上一帧既非前缀关系、
        #   也不复用——修复前每帧 ``_last_typo_pos(content)`` 全段重扫（11600
        #   字符 × 多 pattern，实测 0.4ms/帧、2000 行段落累计约 0.8s）。
        #   活动行窗口判定（``_plain_active_window`` / ``_window_has_core_markup``）
        #   只依赖尾部 ``_PREVIEW_MAX_LINE_CHARS`` 窗口，故仅该窗口需要精确。
        self._para_is_append = False
        self._format_active_cache = None
        self._scan_active_window(content)

    def _scan_active_window(self, content: str) -> None:
        """重扫内容**尾部窗口**的行内触发位置（非追加路径）。

        窗口 = 全文尾部 ``_PREVIEW_MAX_LINE_CHARS`` 字符（与
        ``_plain_active_window`` / ``_window_has_core_markup`` 的判定窗口
        **同一口径**）。三个触发位置（核心字符 / 裸 URL 前缀 / 智能排版）均
        以**全 content 绝对下标**记录：窗口内无触发时记 ``win_start - 1``
        （小于窗口起点 → 判定「窗口外」）。``_para_last_nl`` 同步为全文最后
        一个换行下标。

        仅扫描窗口而非整段：成本有界（<=4096 字符），且不会因活动行较短
        记录下大于判定窗口起点的「无触发」哨兵（见方法体修复说明）。
        """
        nl = content.rfind("\n")
        self._para_last_nl = nl
        n = len(content)
        limit = _PREVIEW_MAX_LINE_CHARS
        # ★ 窗口起点必须与判定函数（``_plain_active_window`` /
        #   ``_window_has_core_markup``）**同一口径**（``max(0, n - limit)``）：
        #   修复前活动行较短时 ``win_start = active_start``（> 判定窗口起点），
        #   窗口内无触发时记录 ``win_start - 1`` 仍 >= 判定阈值 → 被误判为
        #   「窗口内有行内标记」（纯文本活动行永久走格式解析慢路径）。
        if limit > 0:
            win_start = n - limit
            if win_start < 0:
                win_start = 0
        else:
            win_start = 0
        win = content[win_start:]
        idx = _last_core_trigger_pos(win)
        self._para_last_core = win_start + idx if idx >= 0 else win_start - 1
        idx = _last_url_prefix_pos(win)
        self._para_last_url = win_start + idx if idx >= 0 else win_start - 1
        idx = _last_typo_pos(win)
        self._para_last_typo = win_start + idx if idx >= 0 else win_start - 1
        self._para_scan_text = content

    def _plain_active_window(self, content: str) -> bool:
        """活动行渲染窗口是否为「纯文本」（无任何行内触发位置）。

        窗口与 ``_preview_src_lines`` 的口径一致：整段（``len <= 上限``）或
        尾部 ``_PREVIEW_MAX_LINE_CHARS`` 字符。判定依赖
        ``_note_paragraph_triggers`` 增量维护的两个触发位置——与
        ``render_inline`` 的快路径判否（``text_has_inline_markup``）**同一
        口径**，故判定为真时单 Run 快路径必然命中，产出与常规渲染完全一致。

        原实现只跟踪「核心格式字符」且把裸 URL 首字母（``h/f/w``）也算作
        触发字符——英文段落几乎永远判为非纯文本，活动行每帧整段
        ``render_inline``（长段落流式预览的主要成本）。
        """
        # ★ 上下文含缩写定义表时不可走纯文本快路径（普通词可能被缩写替换为
        #   高亮样式，需进入行内解析——与 ``render_inline`` 的快路径例外
        #   同口径）。
        if getattr(self._ctx, "abbr_map", None):
            return False
        n = len(content)
        start = n - _PREVIEW_MAX_LINE_CHARS
        if start < 0:
            start = 0
        if self._para_last_core >= start or self._para_last_url >= start:
            return False
        # 智能排版（--/.../->/(c)/:emoji:/&entity;）同样会把窗口改写为不同文本，
        # 判定窗口需一并排除（``_plain_paragraph_line`` 直接用原文构造单 Run）。
        # 触发位置由 ``_note_paragraph_triggers`` 增量维护 → 此处 O(1)，不再
        # 每帧对 4096 字符窗口切片重扫。
        return self._para_last_typo < start

    def _window_has_core_markup(self, content: str) -> bool:
        """活动行窗口内是否存在行内标记起点（核心格式字符 / 裸 URL 前缀）。

        O(1)：复用 ``_note_paragraph_triggers`` 增量维护的两个触发位置（与
        ``inline_parser.text_has_inline_markup`` 同口径；不含智能排版触发）。
        供单行活动行在「纯文本快路径」与「格式活动行（窗口 + 节流）」之间选择
        ——纯文本（即使快路径被外部关闭）走原生逐行渲染，保持预览等价契约。
        """
        start = len(content) - _PREVIEW_MAX_LINE_CHARS
        if start < 0:
            start = 0
        return self._para_last_core >= start or self._para_last_url >= start

    def _omitted_line(self, dropped: int) -> AnsiLine:
        """预览截断提示行（与代码块预览同一真源）。

        ★ 性能（2026-10）：按 ``dropped`` 值缓存 AnsiLine——长块流式预览每帧
        都带同一个截断提示（``preview_dropped`` 在整行结束后才递增），修复前
        每帧调用 ``render_omitted_line`` 重建行对象（含字符串格式化与 Run
        构造）。缓存对象只读（``_sanitize_lines`` 仅打 ``_esc_checked`` 标记），
        跨帧/跨块复用安全；条目数受 ``dropped`` 取值空间限制，超上限清空。
        """
        cache = self._omitted_cache
        line = cache.get(dropped)
        if line is None:
            from .code import render_omitted_line
            line = render_omitted_line(dropped)
            if len(cache) >= _OMITTED_CACHE_MAX:
                cache.clear()
            cache[dropped] = line
        return line

    def _render_blockquote_preview(self, token) -> list[AnsiLine]:
        from . import blocks as _blocks
        depth = max(1, int(token.meta.get("depth", 1))) - 1
        src = self._preview_src_lines(token.content or "")
        rows = self._line_cache("blockquote").render(
            ("blockquote", depth), src,
            lambda text: _blocks.render_blockquote_lines(text, depth),
        )
        dropped = int(token.meta.get("preview_dropped", 0) or 0)
        if dropped:
            return [self._omitted_line(dropped)] + rows
        return rows

    def _render_container_preview(self, head: AnsiLine, body: list,
                                  dropped: int, kind: str, cache_key,
                                  render_line, indent: str) -> list[AnsiLine]:
        """容器块（告示 / <details> / fenced div）预览的统一渲染。

        正文含块级标记（列表 / 围栏代码 / 引用 / 表格…）→ 子解析后按完整
        Markdown 渲染（与提交路径 ``_render_nested_blocks`` 一致，消除
        「预览纯文本 → 提交变列表」跳变）；否则逐行走行级增量缓存。

        ``render_line(text) -> list[AnsiLine]`` 允许多行产出（行内二维公式）。

        ★ 性能（长容器流式 O(n²)）：正文含块级标记时每帧重渲染整段正文
        （子解析 + 完整 Markdown），成本与正文行数成正比 → 累计 O(n²)
        （200 行列表实测 5.4ms/帧、8k 字符 8s）。现按「正文总行数（含截断
        丢弃数，单调递增）」节流刷新（``_throttle_container_preview``）：
        短正文（< ``_PREVIEW_THROTTLE_FULL_LIMIT`` 行）逐帧实时；长正文按
        ``total//8`` 递增刷新（刷新次数 ~O(log n)，总成本与长度线性）。纯
        文本正文虽走行级增量缓存，但块级标记判定 ``_has_block_markers`` 为
        O(正文) 全扫——一并纳入节流（只渲染新增行的收益得以保持）。
        """
        total = len(body) + max(0, int(dropped or 0))
        key = ("container", kind, cache_key)

        def _render() -> list[AnsiLine]:
            if body and _has_block_markers(body):
                body_tokens = self._preview_sub_parse(body)
                if body_tokens:
                    return self._preview_engine._render_nested_blocks(
                        head, body_tokens, dropped, indent=indent)
            rest = [self._window_preview_line(seg) for seg in body]
            rows = self._line_cache(kind).render(cache_key, rest, render_line)
            if dropped:
                return [head, self._omitted_line(dropped)] + rows
            return [head] + rows

        return self._throttle_container_preview(key, body, total, _render)

    def _throttle_container_preview(self, key, body: list, total: int,
                                    render) -> list[AnsiLine]:
        """容器块预览的行数节流（见 ``_render_container_preview``）。

        与 ``_throttle_preview``（按源码字符数节流二维排版）同族，但容器正文
        会被解析器截断为**尾部滑窗**——不能用「源码前缀关系」判定继续，改用
        「正文总行数（含丢弃数）单调递增 + 重叠行一致」（``_container_body_continuation``）。
        复用 ``self._preview_throttle`` 槽（键 ``("container", kind, cache_key)``
        与其它节流键不冲突；``_clear_preview`` 统一清空）。

        ★ 活动行（未换行的最后一行）内容逐字符增长时行数不变（``delta == 0``）
        ——短正文逐帧刷新（实时）；长正文额外按活动行字符增长节流，避免
        「短行 × 小 chunk」下逐行完成即重渲染（实测 chunk=8 时刷新次数仍与
        行数同阶）。

        Args:
            key: 节流槽（区分容器类型 / 头参数）。
            body: 当前正文行（可能已截断为尾部窗口）。
            total: 正文总行数（``len(body) + dropped``，单调递增）。
            render: 无参渲染回调，返回 ``list[AnsiLine]``。
        """
        tail_len = len(body[-1]) if body else 0
        state = self._preview_throttle.get(key)
        if state is not None and len(state) == 4:
            prev_body, prev_total, rows, prev_tail_len = state
            delta = total - prev_total
            if delta >= 0:
                step = (1 if prev_total < _CONTAINER_PREVIEW_FULL_LINES
                        else max(1, prev_total // 8))
                if (delta == 0
                        and prev_total >= _CONTAINER_PREVIEW_FULL_LINES):
                    # 行数不变（仅活动行增长）：长容器按活动行字符增长节流
                    if tail_len - prev_tail_len < step:
                        return rows
                elif (delta < step
                      and _container_body_continuation(prev_body, body, delta)):
                    return rows
        rows = render()
        self._preview_throttle[key] = (list(body), total, rows, tail_len)
        return rows

    def _preview_head_line(self, key, render) -> AnsiLine:
        """容器块预览**头行**（按静态参数缓存行对象——跨帧身份稳定）。

        告示 / ``<details>`` / fenced div 的头行只取决于类型、标题、折叠态等
        静态参数。修复前每帧调用 ``render_admonition_head`` 等重建：
          - 行对象身份每帧变化 → TUI 行级 styled / 换行缓存全部失效；
          - ``_sanitize_lines`` 因首行未检查而退化为整表扫描（历史行已检查的
            前缀不变式被破坏）。
        缓存后行对象只读复用，两个问题同时消除。条目上限
        ``_PREVIEW_DECOR_CACHE_MAX``（超限清空）。
        """
        line = self._preview_head_cache.get(key)
        if line is None:
            if len(self._preview_head_cache) >= _PREVIEW_DECOR_CACHE_MAX:
                self._preview_head_cache.clear()
            line = render()
            self._preview_head_cache[key] = line
        return line

    def _render_admonition_preview(self, token) -> list[AnsiLine]:
        from . import blocks as _blocks
        atype = str(token.meta.get("type", "NOTE")).upper()
        title = str(token.meta.get("title", "") or "")
        collapsible = bool(token.meta.get("collapsible", False))
        head_text = str(token.meta.get("head_text", "") or "")
        body = list(token.meta.get("body_lines") or [])
        if token.content:
            body = str(token.content).split("\n") + body
        collapsed = bool(token.meta.get("collapsed", False))
        head = self._preview_head_line(
            ("admonition", atype, head_text, title, collapsible, collapsed),
            lambda: _blocks.render_admonition_head(
                atype, head_text, title=title, collapsible=collapsible,
                collapsed=collapsed))
        dropped = int(token.meta.get("preview_dropped", 0) or 0)
        return self._render_container_preview(
            head, body, dropped, "admonition",
            # ★ 节流 / 行级缓存键须含**全部**头参数：修复前缺 ``collapsed``，
            #   同类型同标题但折叠态不同的容器会复用旧预览头（``▶`` vs ``▾``）。
            ("admonition", atype, title, collapsible, collapsed, head_text),
            _blocks.render_admonition_body_lines, indent="    ",
        )

    def _render_details_preview(self, token) -> list[AnsiLine]:
        """``<details>`` 折叠块预览（头 + 正文，与提交路径同语义）。"""
        from . import blocks as _blocks
        summary = str(token.meta.get("summary", "") or "")
        body = list(token.meta.get("body_lines") or [])
        if token.content:
            body = str(token.content).split("\n") + body
        is_open = bool(token.meta.get("open", False))
        head = self._preview_head_line(
            ("details", summary, is_open),
            lambda: _blocks.render_details_head(summary, is_open))
        dropped = int(token.meta.get("preview_dropped", 0) or 0)
        return self._render_container_preview(
            head, body, dropped, "details",
            # ★ 节流 / 行级缓存键须含 ``is_open``：修复前键只有 summary，
            #   `<details open>` 与 `<details>` 同 summary 时复用旧头
            #   （``▶`` / ``▼`` 错配）。
            ("details", summary, is_open),
            _blocks.render_details_body_lines, indent="  ",
        )

    def _render_fenced_div_preview(self, token) -> list[AnsiLine]:
        """Fenced Div（``:::type``）预览（头 + 正文，与提交路径同语义）。"""
        from . import blocks as _blocks
        dtype = str(token.meta.get("type", "NOTE") or "NOTE")
        head_text = str(token.meta.get("head_text", "") or "")
        body = list(token.meta.get("body_lines") or [])
        if token.content:
            body = str(token.content).split("\n") + body
        head = self._preview_head_line(
            ("fenced_div", dtype, head_text),
            lambda: _blocks.render_fenced_div_head(dtype, head_text))
        dropped = int(token.meta.get("preview_dropped", 0) or 0)
        return self._render_container_preview(
            head, body, dropped, "fenced_div",
            # ★ 节流 / 行级缓存键须含 ``head_text``：修复前只有类型名，
            #   ``::: warning`` 与 ``::: warning "标题"`` 复用旧头（标题滞后）。
            ("fenced_div", dtype, head_text),
            _blocks.render_fenced_div_body_lines, indent="  ",
        )

    def _preview_sub_parse(self, lines: list[str]) -> list:
        """预览用子解析（带小容量缓存：同一内容重复帧零成本）。

        `正文含块级标记的告示在流式期间每帧重渲染，缓存键为内容行元组——
        内容未变化的帧（如高频空转）直接复用解析结果。
        """
        key = tuple(lines)
        cached = self._preview_sub_cache.get(key)
        if cached is not None:
            return cached
        try:
            tokens = self._parser._parse_sub_blocks(list(lines))
        except Exception:
            tokens = []
        if len(self._preview_sub_cache) >= _PREVIEW_SUB_CACHE_MAX:
            self._preview_sub_cache.clear()
        self._preview_sub_cache[key] = tokens
        return tokens

    def _render_table_preview(self, token) -> list[AnsiLine]:
        """表格预览：列宽与行渲染的行级增量（``TablePreviewCache``）。

        未闭合表格每次 write 都整表重渲染（列宽对每单元格做行内解析 +
        每行重排）；缓存后列宽不变时只渲染新增行、历史行对象复用
        （UI 侧 styled 缓存因此可命中）。
        """
        rows = token.meta.get("rows") or []
        aligns = token.meta.get("alignments") or []
        # ★ 契约显式化：缓存键用表头元组区分表格实例——修复前恒传 ``()``，
        #   键实际失效、完全依赖内部 ``_header`` 判断（隐性契约，新增字段/
        #   复用实例时易误复用）。表头相同即同一表格的连续预览（键稳定）。
        key = tuple(rows[0]) if rows else ()
        return self._table_preview_cache.render(key, rows, aligns, self._width)

    def _throttle_preview(self, key, src: str, render) -> list[AnsiLine]:
        """二维布局块（数学 / Mermaid 等）预览的节流渲染。

        这类块的排版成本与源码长度成正比，而流式期间每帧都会重排未闭合块
        → 累计 O(n²)。节流口径：``src`` 以上次源码为前缀且增长量小于步长时
        复用上次结果。步长按上次源码长度自适应——短源码（< ``_PREVIEW_THROTTLE_FULL_LIMIT``）
        逐帧刷新（排版成本可忽略，保证实时），长源码按 ``len//8`` 递增
        （刷新次数约 O(log n)，总排版成本与长度线性）。前缀关系破裂（解析器
        重建 / 块切换）时立即重排，保证内容不错位。

        Args:
            key: 节流槽（区分块类型/样式参数）。**不得包含随帧变化的元数据**
                （如截断行数）——否则每帧都会成为新槽位、节流失效（且槽位
                无限累积）。
            src: 当前源码（增长序列）。
            render: 无参渲染回调，返回 ``list[AnsiLine]``。

        Returns:
            本次应显示的预览行（可能复用上次结果）。
        """
        state = self._preview_throttle.get(key)
        if state is not None and state[0] and src.startswith(state[0]):
            prev_len = len(state[0])
            step = (1 if prev_len < _PREVIEW_THROTTLE_FULL_LIMIT
                    else max(1, prev_len // 8))
            if len(src) - prev_len < step:
                return state[1]
        rows = render()
        self._preview_throttle[key] = (src, rows)
        return rows

    def _throttle_preview_sliding(self, key, total: int, first_line: str,
                                  render, tail_len: int = 0) -> list[AnsiLine]:
        """**尾部滑窗**类块（Mermaid）预览的节流渲染（见 ``_throttle_preview``）。

        与 ``_throttle_preview`` 的区别：这类块的源码被解析器截断为
        「首行 + 尾部窗口」（``_PREVIEW_MERMAID_LINES``）——源码不再是增长
        序列而是**滑窗**，``src.startswith(prev)`` 恒不成立 → 前缀节流失效、
        每帧重排（800 边图实测 2s）。改用单调递增的**行数**（``total``）节流，
        并以首行（块类型声明）区分块实例（切换块 → 首行变化 → 立即重排，
        避免复用上一块的陈旧图形）。

        ★ 活动行（未换行的最后一行）内容逐字符增长时行数不变（``delta == 0``）
        ——修复前对长源码直接复用上一帧图形，最后一行（正在输入的内容）
        要等到换行才出现，超长图（≥ ``_PREVIEW_THROTTLE_FULL_LIMIT`` 行）
        每行都有明显滞留。现按活动行字符增长节流（步长 ``max(16, 上次长度//8)``，
        上限 256——滞后不超过活动行的一小段），短源码仍逐帧实时。

        Args:
            key: 节流槽（区分块类型）。
            total: 源码行数 + 截断丢弃行数（单调递增）。
            first_line: 源码首行（块身份锚点）。
            render: 无参渲染回调。
            tail_len: 活动行（源码最后一行）字符数（用于活动行节流）。
        """
        state = self._preview_throttle.get(key)
        if state is not None and len(state) in (3, 4):
            prev_total, prev_first, rows = state[0], state[1], state[2]
            prev_tail = state[3] if len(state) == 4 else 0
            delta = total - prev_total
            if delta >= 0 and first_line == prev_first:
                step = (1 if prev_total < _PREVIEW_THROTTLE_FULL_LIMIT
                        else max(1, prev_total // 8))
                if delta == 0:
                    # 行数不变（仅活动行增长）：短源码逐帧实时；长源码按
                    # 活动行字符增长节流（刷新次数 ~O(log n)）。
                    if prev_total >= _PREVIEW_THROTTLE_FULL_LIMIT:
                        tail_step = max(16, prev_tail // 8)
                        if tail_step > 256:
                            tail_step = 256
                        if tail_len - prev_tail < tail_step:
                            return rows
                elif delta < step:
                    return rows
        rows = render()
        self._preview_throttle[key] = (total, first_line, rows, tail_len)
        return rows

    def _render_math_preview(self, token) -> list[AnsiLine]:
        """数学块流式预览：节流二维排版 + 超长降级为提示框。

        数学排版（分数/根式/大算符/矩阵/上下标的二维布局）成本与公式长度
        成正比，流式期间每帧重排整段公式 → 累计 O(n²)（8k 字符单行公式逐
        8 字符写入实测 ~8s，渲染线程被占满）。节流见 ``_throttle_preview``；
        超过 ``_MATH_PREVIEW_MAX_SRC`` 的超长公式降级为提示框（提交路径仍
        完整排版）。
        """
        src = token.meta.get("source") or ""
        dropped = int(token.meta.get("preview_dropped", 0) or 0)
        from . import math as _math
        if len(src) > _MATH_PREVIEW_MAX_SRC:
            over_key = "math_overflow"
            state = self._preview_throttle.get(over_key)
            if state is None or state[0] != len(src):
                rows = _math.render_math_omitted(len(src))
                self._preview_throttle[over_key] = (len(src), rows)
            return self._preview_throttle[over_key][1]
        key = ("math",)
        rows = self._throttle_preview(
            key, src, lambda: _math.render_math_block(src, dropped=dropped))
        # 提示框槽与正文槽互斥：本次为正文预览时清理残留的 overflow 槽
        self._preview_throttle.pop("math_overflow", None)
        return rows

    def _render_mermaid_preview(self, token) -> list[AnsiLine]:
        """Mermaid 块流式预览：节流图形布局（见 ``_throttle_preview_sliding``）。

        图形布局成本随节点/边数量（即源码长度）增长，逐帧重排同样退化为
        O(n²)；节流后与长度线性。源码行数已由解析器按 ``_PREVIEW_MERMAID_LINES``
        截断为「首行 + 尾部窗口」（超出部分带省略提示）——源码是**滑窗**而非
        增长序列，故用 ``_throttle_preview_sliding``（按行数节流 + 首行锚定）。
        """
        src = token.meta.get("source") or ""
        dropped = int(token.meta.get("preview_dropped", 0) or 0)
        from . import mermaid as _mermaid
        first_line = src.split("\n", 1)[0] if src else ""
        total = (src.count("\n") + 1 if src else 0) + dropped
        # 活动行（未换行的最后一行）长度：长图按字符增长节流刷新，避免
        # 「正在输入的节点/边要等换行才显示」的滞留（见
        # ``_throttle_preview_sliding``）。
        tail_len = len(src.rsplit("\n", 1)[-1]) if src else 0
        return self._throttle_preview_sliding(
            ("mermaid",), total, first_line,
            lambda: _mermaid.render_mermaid_block(src, dropped=dropped),
            tail_len=tail_len)

    def _render_front_matter_preview(self, token) -> list[AnsiLine]:
        """Front Matter 流式预览：节流键值卡片渲染（与 ``_throttle_preview`` 同族）。

        卡片渲染对每行键值做行内解析 + 对齐拼装，成本与行数成正比；流式期间
        每帧重建整张卡片（解析器已按 ``_PREVIEW_MAX_LINES`` 截断行数）仍会
        累计 O(n²)。节流后刷新次数约 O(log n)。

        ★ 省略行数实时性：预览正文截断为**前** ``_PREVIEW_MAX_LINES`` 行
        （固定前缀），后续新增行只改变 ``preview_dropped``——修复前节流命中
        时直接复用上一帧整卡，省略提示行的数字会滞后到下一次步进刷新
        （最多 ``len//8`` 行）。现节流状态额外记录 ``dropped``，仅行数变化
        时复用卡片正文并**替换省略提示行**（O(1)），数字始终准确。
        """
        if token.meta.get("fallback"):
            # ★ 未闭合 Front Matter 的普通 Markdown 回退预览（解析器在未见到
            #   闭合定界符时走此路径，与 ``_flush_front_matter`` 的 EOF 回退
            #   同语义）。``_throttle_preview`` 按源码前缀节流子渲染（长文档
            #   不每帧全文重解析）。
            src = str(token.meta.get("source") or "")
            dropped = int(token.meta.get("preview_dropped", 0) or 0)
            rows = self._throttle_preview(
                ("front_matter_fallback",), src,
                lambda: self._render_markdown_fallback(src),
            )
            if dropped:
                return [self._omitted_line(dropped)] + rows
            return rows
        src = token.content or ""
        dropped = int(token.meta.get("preview_dropped", 0) or 0)
        from . import blocks as _blocks
        key = ("front_matter",)
        state = self._preview_throttle.get(key)
        if state is not None and len(state) == 3:
            prev_src, prev_dropped, rows = state
            if src.startswith(prev_src):
                prev_len = len(prev_src)
                step = (1 if prev_len < _PREVIEW_THROTTLE_FULL_LIMIT
                        else max(1, prev_len // 8))
                if len(src) - prev_len < step:
                    if dropped == prev_dropped:
                        return rows
                    return self._patch_omitted_row(rows, prev_dropped, dropped)
        rows = _blocks.render_front_matter(token)
        self._preview_throttle[key] = (src, dropped, rows)
        return rows

    def _render_markdown_fallback(self, src: str) -> list[AnsiLine]:
        """未闭合 Front Matter 的回退预览：按普通 Markdown 渲染源文本。

        独立子渲染器（不改本渲染器状态）；子解析器先置 ``_doc_started=True``
        跳过文档头 Front Matter 识别——否则首行定界符（``---``）会再次被识别
        为 Front Matter 预览，导致递归。渲染异常降级为逐行文本。
        """
        try:
            sub = AnsiStreamRenderer(width=self._width)
            sub._parser._doc_started = True
            sub.write(src)
            sub.close()
            return list(sub.take_lines())
        except Exception:
            import logging as _logging

            _logging.getLogger(__name__).debug(
                "Front Matter 回退预览异常，降级逐行文本", exc_info=True,
            )
            return [AnsiLine.of(line) for line in src.split("\n")]

    def _patch_omitted_row(self, rows: list[AnsiLine], prev_dropped: int,
                           dropped: int) -> list[AnsiLine]:
        """复用 Front Matter 卡片时替换省略提示行（仅省略行数变化）。

        ``render_front_matter`` 的输出结构固定为 ``[头行] + [省略行?] + 正文``
        ——``preview_dropped > 0`` 时索引 1 即省略行。返回浅拷贝（正文行对象
        跨帧复用），调用方仍不得原地修改。
        """
        if prev_dropped == dropped:
            return rows
        out = list(rows)
        if prev_dropped and dropped:
            if len(out) > 1:
                out[1] = self._omitted_line(dropped)
        elif prev_dropped:
            if len(out) > 1:
                del out[1]
        elif dropped:
            out.insert(1, self._omitted_line(dropped))
        return out

    def _reset_code_preview_cache(self) -> None:
        """清空代码块预览增量缓存（块闭合/预览清空时调用）。"""
        self._code_preview_key = None
        self._code_preview_rows = []
        self._code_preview_n = 0
        self._code_active_len = 0
        self._code_preview_content = ""
        self._code_preview_full_src = []
        self._code_preview_version = 0
        self._code_preview_out_key = None
        self._code_preview_out = None

    @staticmethod
    def _code_num_width(total: int, linenostart: int = 1,
                        linenostep: int = 1) -> int:
        """行号列宽（与 ``ansi.code.highlight_code_lines`` 同一规则）。"""
        from .code import code_line_number_width
        return code_line_number_width(total, linenostart, linenostep)

    def _code_lines_from_content(self, src: str) -> tuple[list[str], bool]:
        """兼容路径：从 ``content`` 字符串增量 split 出完整行列表。

        返回 ``(full_lines, reset_rows)``——``reset_rows=True`` 表示本次内容与
        缓存无前缀关系（首次 / 分歧），调用方需重置高亮缓存。

        缓存上次 content 与行列表：新 content 以旧为前缀时只 split 增量片段并
        就地扩展（避免每帧 O(全文) split）。解析器预览 token 走 ``meta["lines"]``
        （不经此路径）；此路径服务测试 / 旧接口。
        """
        if not src:
            self._code_preview_content = ""
            self._code_preview_full_src = []
            return [], True
        old_content = self._code_preview_content
        if old_content and src.startswith(old_content):
            delta = src[len(old_content):]
            full_lines = self._code_preview_full_src
            if delta:
                parts = delta.split("\n")
                if full_lines:
                    full_lines[-1] = full_lines[-1] + parts[0]
                    if len(parts) > 1:
                        full_lines.extend(parts[1:])
                else:
                    full_lines = parts
                    self._code_preview_full_src = full_lines
            self._code_preview_content = src
            return full_lines, False
        full_lines = src.split("\n")
        self._code_preview_content = src
        self._code_preview_full_src = full_lines
        return full_lines, True

    @staticmethod
    def _code_active_window(src_lines: list[str], start: int, n: int) -> list[str]:
        """代码块预览「活动行」（未换行尾行）的渲染源，超长时取尾部窗口。

        pygments 词法高亮的成本与行长度成正比；流式期间活动行每帧重渲，超长
        单行（minified JSON / base64 / 长 URL）会退化为 O(n²)。仅对**活动行**
        取 ``_CODE_ACTIVE_MAX_CHARS`` 字符的尾部窗口——始终显示**最新**内容，
        单帧成本封顶。已确定的历史行不受影响（它们由逐行高亮缓存复用）。
        提交路径仍渲染完整行，预览窗口只影响流式中间态的可见长度。

        调用契约：``start``、``n`` 为活动行区间（通常恰为最后一行
        ``n-1..n``）；返回新列表（不修改调用方/解析器持有的行列表）。
        """
        if n <= start:
            return []
        limit = _CODE_ACTIVE_MAX_CHARS
        out: list[str] = []
        last = n - 1
        for idx in range(start, n):
            line = src_lines[idx]
            if limit > 0 and idx == last and len(line) > limit:
                out.append(line[-limit:])
            else:
                out.append(line)
        return out

    def _render_code_preview(self, token) -> list[AnsiLine]:
        """代码块流式预览：按行增量高亮缓存 + 尾部截断省略提示。

        逐行高亮对「只追加」的流式输入可安全缓存（``highlight_code_lines``
        本身逐行处理、无跨行状态）——修复前每次 write 对整段预览（最多
        ``_PREVIEW_MAX_LINES`` 行）重新词法高亮，600 行代码流式输出实测约
        27s，渲染线程在 30Hz（当时帧率）下近乎满载，进而造成命令队列背压。

        增量口径（每次 write 最多渲染 2 行）：
          - **已确定行**（``src_lines[:-1]``）按行数增量渲染；某行升格为完整
            行时以其**最终内容**渲染一次并写入逐行高亮缓存（``use_cache=True``）
            ——闭合提交时命中该缓存，免整块重新词法高亮（300 行实测
            110ms → 0.3ms）；
          - **活动行**（未换行的最后一行，内容逐帧变化）每帧重渲
            （``use_cache=False``——不污染共享缓存，否则每个中间前缀都会成为
            缓存条目并触发整体清空）。

        ★ 修复前只按「行数增加」增量渲染：行数不变时活动行的新内容被忽略
        （预览显示陈旧文本），且某行升格时其槽位保留旧内容（预览出现重复/
        错位行），完整行也从未以最终内容渲染（闭合提交时全部行缓存失效）。
        """
        from . import code as _code

        lang = token.meta.get("lang", "")
        title = token.meta.get("title", "")
        closed = bool(token.meta.get("closed", True))
        dropped = int(token.meta.get("preview_dropped", 0) or 0)

        # 解析器预览 token 直接携带行列表（``meta["lines"]``，尾部活动行为空
        # 时零拷贝复用内部缓冲）——免除每帧 ``"\n".join`` + 渲染层 ``split``
        # 的 O(全文) 往返；仅兼容路径（测试 / 旧接口）才从 ``content`` 增量 split。
        provided = token.meta.get("lines")
        if provided is not None:
            full_lines = provided
            reset_rows = False
        else:
            full_lines, reset_rows = self._code_lines_from_content(token.content or "")

        # 逻辑总行数 = 解析器预览缓冲丢弃的最旧行 + 当前仍保留的行。
        # ``full_lines`` 是滑窗后的尾部窗口（行号从 ``dropped + 1`` 起），
        # 与 ``_committed_code_lines``（块内绝对已提交行数）不在同一坐标系
        # ——修复前直接 ``skip = min(committed, len(full_lines))``，当
        # ``dropped > 0`` 时会跳过尚未提交的行（甚至把预览全部吞掉）。
        total_source_lines = dropped + len(full_lines)
        # 超长代码块的分段提交：已提交的前 skip 行由 committed 显示，预览只
        # 呈现尚未提交的尾部（否则同一批行在 committed 与 preview 中重复显示）。
        # 已提交行在 ``full_lines`` 坐标系中的偏移 = committed - dropped。
        skip = self._committed_code_lines - dropped
        if skip < 0:
            skip = 0
        elif skip > len(full_lines):
            skip = len(full_lines)
        src_lines = full_lines[skip:] if skip else full_lines
        hl_raw = token.meta.get("highlight_lines") or ()
        hl = list(hl_raw) if hl_raw else None
        linenos = bool(token.meta.get("linenos", False))
        lineno_start = int(token.meta.get("lineno_start", 1) or 1)
        lineno_step = int(token.meta.get("lineno_step", 1) or 1)
        # 行号列宽随总行数位数变化（2→3 位时历史行需重建以保持对齐）——
        # 纳入缓存键，宽度变化时整体重渲染一次（跨越 99/999 行的罕见时刻）。
        num_width = (self._code_num_width(total_source_lines,
                                          lineno_start, lineno_step)
                     if linenos else 0)
        # 首行纳入缓存键：内容「滑窗」（列表项内块级预览截断为尾部窗口）时
        # 前缀不再稳定，必须重置增量缓存，否则沿用旧行导致内容错位。
        # ★ 单行内容（首行即活动行、内容逐帧增长）只取前 64 字符作锚点——
        #   否则每帧 key 都变化 → 缓存每帧重置、增量高亮与活动行节流全部失效
        #   （20 万字符单行实测退化为每帧整块重渲）。
        if not full_lines:
            first_line = ""
        elif len(full_lines) > 1:
            first_line = full_lines[0]
        else:
            first_line = full_lines[0][:64]
        key = (lang, self._code_theme, skip, dropped, tuple(hl or ()), num_width,
               first_line, lineno_start, lineno_step)
        if reset_rows or key != self._code_preview_key:
            self._code_preview_key = key
            self._code_preview_rows = []
            self._code_preview_n = 0
            self._code_active_len = 0
            self._code_preview_version += 1
            self._code_preview_out_key = None
            self._code_preview_out = None
        rows = self._code_preview_rows
        # ★ 增量高亮（修正「活动行内容变化未刷新」）：``src_lines`` 的**最后
        #   一行**是尚未换行的活动行（内容逐帧增长），其前 ``n-1`` 行是已确定
        #   的完整行。修复前只按「行数增加」增量渲染——行数不变时活动行的新
        #   内容被忽略（预览显示陈旧文本；某行升格为完整行时其槽位保留旧内容），
        #   且完整行从未以最终内容渲染 → ``_LINE_HIGHLIGHT_CACHE`` 无对应条目，
        #   闭合提交时整块重新词法高亮（300 行实测约 110ms，阻塞渲染线程）。
        #   现改为：已确定行按行数增量渲染（升格时以最终内容渲染一次并入缓存），
        #   活动行每帧重渲（O(1) 行）。
        n = len(src_lines)
        stable_prev = self._code_preview_n - 1 if self._code_preview_n else 0
        if stable_prev > n - 1:
            stable_prev = n - 1 if n else 0
        # ★ 性能（超长活动行节流）：活动行长度超过 ``_CODE_ACTIVE_THROTTLE_MIN``
        #   （32KB）后不再逐帧重渲，按增长步长刷新（步长上限 256 字符，保证
        #   预览滞后不超过尾部窗口的一半）。中等长度行（数 KB 级）保持逐帧
        #   实时——「活动行最新内容可见」的契约不受影响；提交路径始终完整渲染。
        if self._code_active_throttled(n, src_lines):
            return self._code_preview_output(
                rows, skip, title, lang, dropped, closed,
                total_source_lines, self._committed_code_lines)
        changed = False
        if len(rows) > stable_prev:
            del rows[stable_prev:]
            changed = True
        if n > stable_prev:
            changed = True
            # 已确定行（不含活动行）走带缓存的逐行高亮（升格时以最终内容
            # 渲染一次并进 ``_LINE_HIGHLIGHT_CACHE``——闭合提交时命中，
            # 免整块重新词法高亮）。
            stable_new = n - 1
            if stable_new > stable_prev:
                rows.extend(
                    _code.highlight_code_lines(
                        src_lines[stable_prev:stable_new], lang, self._code_theme,
                        highlight_lines=hl,
                        start_index=dropped + skip + stable_prev + 1,
                        linenos=linenos,
                        total_lines=total_source_lines,
                        linenostart=lineno_start,
                        linenostep=lineno_step,
                    )
                )
            # 活动行（最后一行，内容逐帧变化）：每帧重渲以保证预览实时，
            # 但不写入共享缓存（否则活动行的每个中间前缀都会成为缓存条目，
            # 持续膨胀并可能触发整体清空）。
            # ★ 性能（超长单行）：活动行只词法高亮**尾部窗口**
            #   （``_CODE_ACTIVE_MAX_CHARS``）——pygments 高亮成本与行长度成正
            #   比，无窗口时 minified JSON / base64 等超长单行（可达数十万字符）
            #   每帧重解析整行，累计 O(n²)（20 万字符单行实测 35s）。窗口始终
            #   含**最新**内容，故刷新实时、无滞后；提交时仍完整渲染。
            rows.extend(
                _code.highlight_code_lines(
                    self._code_active_window(src_lines, stable_new, n),
                    lang, self._code_theme,
                    highlight_lines=hl,
                    start_index=dropped + skip + stable_new + 1,
                    linenos=linenos,
                    total_lines=total_source_lines,
                    linenostart=lineno_start,
                    linenostep=lineno_step,
                    use_cache=False,
                )
            )
        self._code_preview_n = n
        if changed:
            self._code_preview_version += 1
        return self._code_preview_output(
            rows, skip, title, lang, dropped, closed,
            total_source_lines, self._committed_code_lines)

    def _code_active_throttled(self, n: int, src_lines: list[str]) -> bool:
        """超长活动行的帧成本节流：判断是否可沿用上一帧的活动行。

        仅当以下条件全部满足时跳过重渲：

          - 行数未变（``n == self._code_preview_n``，即只有活动行在增长）；
          - 活动行长度超过 ``_CODE_ACTIVE_THROTTLE_MIN``（中等长度行逐帧实时
            ——「活动行最新内容可见」的既有契约在 8K 级行上完全保持）；
          - 相对上次重渲的长度增长未达步长（``prev // 16``，下限 64、上限
            ``_CODE_ACTIVE_THROTTLE_MAX_STEP``）。

        步长上限保证滞后不超过尾部窗口的一半，窗口化预览中始终能看到接近
        最新的内容；块闭合 / 提交路径始终完整渲染。
        """
        if n <= 0:
            return False
        active_len = len(src_lines[n - 1])
        prev = self._code_active_len
        if (prev and n == self._code_preview_n
                and active_len > _CODE_ACTIVE_THROTTLE_MIN):
            step = max(64, prev // 16)
            if step > _CODE_ACTIVE_THROTTLE_MAX_STEP:
                step = _CODE_ACTIVE_THROTTLE_MAX_STEP
            if active_len - prev < step:
                return True
        self._code_active_len = active_len
        return False

    def _code_preview_output(self, rows: list, skip: int, title: str, lang: str,
                             dropped: int, closed: bool,
                             total_lines: int = 0,
                             committed: int = 0) -> list[AnsiLine]:
        """拼装代码块预览行（围栏/标题 + 省略提示 + 尾部窗口 + 关闭围栏）。

        ★ 输出缓存：活动行被节流 / 预览内容未变化的帧复用同一列表对象——
        免每帧对最多 200 行做尾部切片与列表重建，同时让 TUI 预览快照引用
        稳定（``take_preview_lines`` 同一对象 → use_memo 命中）。
        """
        from .._block_parser import RegexFreeBlockParser

        limit = RegexFreeBlockParser._PREVIEW_MAX_LINES
        committed = max(0, int(committed or 0))
        total_lines = max(int(total_lines or 0), committed)
        out_key = (self._code_preview_version, skip, title, lang, dropped,
                   closed, limit, total_lines, committed)
        cached = self._code_preview_out
        if cached is not None and out_key == self._code_preview_out_key:
            return cached
        if len(rows) > limit:
            visible = rows[-limit:]
        else:
            visible = rows
        # 省略行数 = 逻辑总行数 - 已提交（已在 committed 显示）- 预览实际
        # 显示的行数。修复前用 ``len(rows) - limit + dropped``：分段提交后
        # 已提交行会被重复计入省略提示（且 ``rows`` 因 skip 坐标系错误可能
        # 为空）。
        omitted = max(0, total_lines - committed - len(visible))
        out: list[AnsiLine] = []
        if committed == 0:
            # 打开围栏/标题已随首段提交时不重复
            if title:
                out.append(self._preview_title_line(title))
            out.append(self._preview_fence_line(lang))
        if omitted:
            # ★ 复用按省略数缓存的行对象（与 UI 行级 styled 缓存键口径一致）
            out.append(self._omitted_line(omitted))
        out.extend(visible)
        if closed:
            out.append(self._preview_close_fence_line())
        self._code_preview_out_key = out_key
        self._code_preview_out = out
        return out

    def _preview_fence_line(self, lang: str) -> AnsiLine:
        """代码块预览打开围栏行（按 lang 缓存行对象——跨帧身份稳定）。"""
        line = self._preview_fence_cache.get(lang)
        if line is None:
            from . import code as _code

            if len(self._preview_fence_cache) >= _PREVIEW_DECOR_CACHE_MAX:
                self._preview_fence_cache.clear()
            line = _code.render_fence_line(lang)
            self._preview_fence_cache[lang] = line
        return line

    def _preview_title_line(self, title: str) -> AnsiLine:
        """代码块预览标题行（按 title 缓存行对象——跨帧身份稳定）。"""
        line = self._preview_title_cache.get(title)
        if line is None:
            from . import code as _code

            if len(self._preview_title_cache) >= _PREVIEW_DECOR_CACHE_MAX:
                self._preview_title_cache.clear()
            line = _code.render_title_line(title)
            self._preview_title_cache[title] = line
        return line

    def _preview_close_fence_line(self) -> AnsiLine:
        """代码块预览关闭围栏行（单例——跨帧身份稳定）。"""
        line = self._preview_close_fence
        if line is None:
            from . import code as _code

            line = _code.render_close_fence_line()
            self._preview_close_fence = line
        return line

    def take_preview_lines(self) -> list[AnsiLine]:
        """返回当前未闭合块预览行（全量，不消费——UI 每次整体替换）。

        与 ``take_lines`` 不同：预览是「当前未闭合状态的整体快照」，UI 侧
        以**替换**语义使用（每次 write 后用最新预览替换上一帧预览），因此
        本方法不清空缓冲；``close()`` 后预览恒为空列表。

        ★ 稳定快照（性能）：预览内容未变化（渲染器复用同一批行对象）时
        返回**同一列表对象**——TUI 侧据此保持 ``block.preview_lines`` 引用
        不变，ChatView use_memo 与 styled 缓存跨帧命中（免每帧列表复制与
        全部预览行 Element 重建）。调用方仍**不得原地修改**返回列表。
        """
        lines = self._sanitize_lines(self._preview_lines)
        snap = self._preview_snapshot
        if snap is not None and len(snap) == len(lines) and all(
                a is b for a, b in zip(snap, lines)):
            return snap
        # ★ 快照必须与内部可变列表分离：``_preview_lines`` 可能直接是
        #   ``LinePreviewCache._rows`` 等在下次 write 中被原地 del/extend 的
        #   列表。修复前把 ``lines`` 本身存为快照——内容原地变化后 snap 与
        #   lines 是同一对象，身份比较恒真、返回的快照已原地变化 → TUI 侧
        #   「preview_lines 引用不变 = 内容不变」的缓存/use_memo 全部失效
        #   （流式预览冻结在旧内容，提交时才跳变）。这里复制一层稳定快照，
        #   内容变化时返回新 list（行对象仍复用 → 行级 styled 缓存命中）。
        self._preview_snapshot = list(lines)
        return self._preview_snapshot

    def close(self) -> None:
        """关闭渲染器：flush 解析器残差并渲染（幂等）。

        流式 markdown 结束时在末尾渲染 TOC（目录，若 ctx.toc 有标题）。
        """
        if self._closed:
            return
        self._closed = True
        try:
            tokens = self._parser.flush()
            tokens = self._pipeline.process(tokens, self._ctx)
            for token in tokens:
                # [TOC] 标记在 flush 残差中同样就地渲染
                if token.type is TokenType.TOC_MARKER:
                    self._lines.extend(self._render_toc())
                    continue
                self._lines.extend(self._engine.render(token))
            # ★ 文档尾附录：脚注定义列表 + 参考式链接列表（与解析层同源语义）。
            #   仅当文档实际定义过脚注 / 参考链接时才输出（无定义零额外行）。
            self._lines.extend(self._render_footnotes())
            self._lines.extend(self._render_ref_links())
        finally:
            self._engine.reset()
            self._clear_preview()

    # ── 文末附录（脚注 / 参考链接） ───────────────────

    def _render_footnotes(self) -> list[AnsiLine]:
        """渲染脚注定义列表（按引用顺序，未引用者按字母序排末尾）。"""
        fn_map = getattr(self._ctx, "fn_map", None)
        if not fn_map:
            return []
        fn_order = list(getattr(self._ctx, "fn_order", ()) or ())
        ordered = [r for r in fn_order if r in fn_map]
        ordered.extend(sorted(set(fn_map.keys()) - set(ordered)))
        lines: list[AnsiLine] = [
            AnsiLine.of("\u2500" * max(1, self._width), Style(fg=240)),
        ]
        fn_blocks = getattr(self._ctx, "fn_blocks", None) or set()
        for i, ref_id in enumerate(ordered, 1):
            content = fn_map.get(ref_id)
            if content is None:
                continue
            if ref_id in fn_blocks:
                # ★ 块级脚注（列表 / 代码 / 引用 / 表格 / 多段落）：按完整
                #   Markdown 子解析渲染，续行缩进对齐 ``[n] `` 之后。
                lines.extend(self._render_footnote_blocks(i, str(content)))
                continue
            # 多段落脚注（正文含 ``\n``）→ 逐段渲染为多行，续行缩进对齐；
            # 段间空行不输出（避免脚注列表被空行割裂）。
            segs = [s for s in str(content).split("\n") if s.strip()] or [""]
            for si, seg in enumerate(segs):
                line = AnsiLine.of(
                    f"  [{i}] " if si == 0 else "      ", Style(fg=45))
                for run in render_inline(seg, ctx=self._ctx):
                    line.append_run(run)
                if si == len(segs) - 1:
                    line.append(" \u21a9", Style(fg=45, dim=True))
                lines.append(line)
        return lines

    def _render_footnote_blocks(self, index: int, content: str) -> list[AnsiLine]:
        """块级脚注正文 → 渲染行（首行 ``[n] ``、续行 6 空格缩进）。

        正文经子解析器按完整 Markdown 语义渲染（列表 / 代码块 / 引用 / 表格
        / 多段落），与容器块（``<details>`` / 告示）同一机制。
        """
        from .style import Style as _Style
        rows: list[AnsiLine]
        try:
            lines = content.split("\n")
            tokens = self._parser._parse_sub_blocks(lines)
            if tokens:
                rendered = self._preview_engine._render_nested_blocks(
                    AnsiLine.of(""), tokens, indent="")
                # 去掉 ``_render_nested_blocks`` 的占位头行（空行）
                if rendered and not rendered[0].runs:
                    rendered = rendered[1:]
                rows = rendered
            else:
                rows = [AnsiLine.of(seg) for seg in lines if seg.strip()]
        except Exception:
            import logging as _logging
            _logging.getLogger(__name__).debug(
                "块级脚注渲染异常，降级为逐行文本", exc_info=True)
            rows = [AnsiLine.of(seg) for seg in content.split("\n") if seg.strip()]
        if not rows:
            rows = [AnsiLine()]
        while len(rows) > 1 and not rows[-1].runs:
            rows.pop()
        out: list[AnsiLine] = []
        last_visible = max((k for k, r in enumerate(rows) if r.runs), default=0)
        for k, row in enumerate(rows):
            if not row.runs:
                out.append(AnsiLine())
                continue
            line = AnsiLine.of(f"  [{index}] " if k == 0 else "      ",
                               _Style(fg=45))
            for run in row.runs:
                line.append_run(run)
            if k == last_visible:
                line.append(" \u21a9", _Style(fg=45, dim=True))
            out.append(line)
        return out

    def _render_ref_links(self) -> list[AnsiLine]:
        """渲染参考式链接定义列表（``[id]: url "title"``）。"""
        ref_map = getattr(self._ctx, "ref_map", None)
        if not ref_map:
            return []
        lines: list[AnsiLine] = [
            AnsiLine.of(""),
            AnsiLine.of("\U0001f517 \u5f15\u7528\u94fe\u63a5", Style(fg=45, bold=True)),
            AnsiLine.of("\u2500" * max(1, self._width), Style(fg=240)),
        ]
        for ref_id, pair in sorted(ref_map.items()):
            try:
                url, title = pair
            except (TypeError, ValueError):
                url, title = pair, ""
            line = AnsiLine.of(f"  [{ref_id}] {url}", Style(fg=45, underline=True))
            if title:
                line.append(f' "{title}"', Style(fg=240, italic=True))
            lines.append(line)
        return lines

    def take_lines(self) -> list[AnsiLine]:
        """取出全部已渲染行（消费缓冲）。

        ★ 消毒残留原始 ANSI：markdown 源文本可能透传输入里的原始转义序列
        （如子代理结果内嵌 read 高亮、模型原文）。保留进 ``Run.text``
        会让宽度测量把转义码当可见字符（宽度膨胀 → 误触发 wrap），
        ``wrap_line`` 逐字符截断把转义序列拦腰截断（残留 ``;49;00m``）渲染
        错乱。输出统一消毒——**合法 SGR 解析为 Run 样式保留颜色**（问题8：
        修复前一律剥离，模型/工具的合法高亮被误伤），非 SGR 控制序列/孤立
        ESC 移除（防注入）；无 ESC 时零拷贝原样返回（fast path）。
        """
        lines = self._lines
        self._lines = []
        return self._sanitize_lines(lines)

    @staticmethod
    def _sanitize_lines(lines: list[AnsiLine]) -> list[AnsiLine]:
        """ANSI 消毒：合法 SGR → Run 样式（保留颜色），其余控制序列移除。

        ★ 行级缓存（``AnsiLine._esc_checked``）：预览/已渲染行跨帧复用同一
        AnsiLine 对象，已确认无转义序列的行直接跳过扫描——避免每帧对全部行
        重扫（大预览下 ``_has_esc`` 曾占预览刷新耗时一半以上）。

        ★ 性能（2026-10，未检查行定位）：流式预览的行列表形态是「历史复用行
        （已检查）+ 尾部新增行（未检查）」，已检查行构成**前缀**。故仅在**首行
        即未检查**（整表/整段重建，如容器头每帧新建）时从头扫描；否则从尾部
        回扫定位「尾部连续未检查区间」的起点，只检查该区间——成本由
        O(预览行数) 降为 O(新增行数)（200 行预览每帧约 20µs、长段落流式
        累计约 150ms）。检查推进仍按原顺序，保持「已检查构成前缀」不变式。
        """
        n = len(lines)
        if n == 0:
            return lines

        if lines[0]._esc_checked:
            i = n - 1
            while i >= 0 and lines[i]._esc_checked:
                i -= 1
            if i < 0:
                return lines  # 全部已检查
            j = i
            while j >= 0 and not lines[j]._esc_checked:
                j -= 1
            idx = j + 1
        else:
            idx = 0

        # 只扫描未检查的尾部：全部干净则打标记并零构建返回原 list
        dirty = False
        for i in range(idx, n):
            line = lines[i]
            if line._esc_checked:
                continue
            if _runs_have_esc(line.runs):
                dirty = True
                break
            line._esc_checked = True
        if not dirty:
            return lines

        # 有原始转义序列 / 危险控制字符（罕见）→ 全量消毒
        # ★ 2026-10-23（用户报障：流式输出偶发写到下屏分割线）：快速路径
        #   判据从「无 ESC 且无 BEL」扩展为「无任何渲染禁止的控制字符」
        #   （C0 除 \t / DEL / C1）——修复前 ``\x0b``/``\x0c``/``\x08`` 等
        #   直接走快速路径原样进入渲染文本：宽度按 0 计，终端却执行换行/
        #   回退动作，整屏错位一行。清洗统一走 ``ansi_to_runs``（只保留
        #   SGR，其余序列丢弃、危险控制字符剔除）。
        from src._ansi_text import has_dangerous_control, sanitize_control_text

        from .helpers import ansi_to_runs
        out: list[AnsiLine] = []
        for line in lines:
            if line._esc_checked:
                out.append(line)
                continue
            new_line = AnsiLine(cont_prefix=line.cont_prefix)
            for r in line.runs:
                text = r.text or ""
                if not has_dangerous_control(text):
                    # 干净 run 原样保留（含 Run.block——行内二维公式布局，
                    # 修复前 append 只传 text/style/link 会丢掉 block）。
                    new_line.append_run(r)
                    continue
                block = getattr(r, "block", None)
                if block is not None:
                    # 含控制字符且带多行块：清洗后合并为单一 run 并保留 block
                    # （block 的 text 是展平降级文本；拆成多 run 会重复显示
                    # 降级文本，因为行内解析会跳过带 block 的 run 的 text）。
                    cleaned_parts: list[str] = []
                    for sub in ansi_to_runs(text, r.style):
                        clean = sanitize_control_text(sub.text)
                        if clean:
                            cleaned_parts.append(clean)
                    new_line.append("".join(cleaned_parts), r.style,
                                    getattr(r, "link", None), block)
                    continue
                for sub in ansi_to_runs(text, r.style):
                    clean = sanitize_control_text(sub.text)
                    if clean:
                        new_line.append(clean, sub.style,
                                        getattr(r, "link", None))
            new_line._esc_checked = True
            out.append(new_line)
        return out

    @property
    def lines(self) -> list[AnsiLine]:
        """当前已渲染行（不消费）。"""
        return self._lines

    @property
    def is_closed(self) -> bool:
        return self._closed
