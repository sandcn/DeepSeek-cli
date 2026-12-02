"""TokenStreamOptimizer — 合并连续段落/空行 Token，减少冗余输出。"""

from __future__ import annotations

import logging

from ..pipeline import TokenFilter
from ..types import Token, TokenType, RenderContext

_logger = logging.getLogger(__name__)


class TokenStreamOptimizer(TokenFilter):
    """Token 流优化器：合并/压缩连续 Token 减少冗余输出。

    优化规则：
      1. 合并连续 PARAGRAPH Token（相邻、其间无空行）→ 用换行连接 content
      2. 压缩连续 2+ 个 EMPTY_LINE → 保留 1 个
      3. 同一列表内相邻列表项（LIST_ITEM）之间的空行丢弃（紧凑列表）；
         **不同列表**（有序 ↔ 无序、``1.`` ↔ ``1)``、层级回退、列表项内
         新段落）之间的空行保留——否则两个列表 / 列表与后文段落会粘连
      4. 其余块（段落 / 标题 / 代码块 / 表格 / 引用 / 告示 / HTML …）之前
         的空行保留 1 个（Markdown 分段语义）；文档首尾空行丢弃

    ★ 修复（流式 markdown 段落粘连）：修复前规则 4 只对「非段落」保留空行
      ——``EMPTY_LINE`` 分支判断 ``self._prev_type is EMPTY_LINE and curr is
      PARAGRAPH`` 时**恒成立**（``_empty_count > 0`` 说明上一 Token 必是空行），
      于是所有「段落前的空行」被无条件丢弃：多段回答的段落之间、代码块 /
      表格 / 引用 / 告示与后续段落之间全部紧贴，且与「标题前空行保留」形成
      不对称排版。现统一为「保留 1 个空行」，仅列表项间（同一列表）与文档
      首尾特殊处理。

    用法：
      pipeline.add_filter(TokenStreamOptimizer())
    """

    def __init__(self):
        super().__init__()
        # ★ 跨 feed 状态（流式）：连续空行计数 / 上一 Token 类型 / 列表层级与
        #   列表族 / 已产出内容标记跨 feed 保留——修复前每次 process 重置，
        #   跨 chunk 的连续空行压缩与列表边界空行处理失效（同一列表被 chunk
        #   拆分时空行判定不一致），且 chunk 边界落在空行之后时空行会被整段
        #   丢弃（``result`` 为本批局部列表，看不出文档已有内容）。
        self._list_depth: int | None = None
        #: 上一列表项的「列表族」（``("bullet",)`` / ``("ordered", 分隔符)``）
        #: ——空行后同级列表项是否属于**同一列表**（决定空行丢弃/保留）。
        self._list_family: tuple | None = None
        self._empty_count = 0
        self._prev_type: TokenType | None = None
        #: 是否已向调用方产出过可见 Token（跨 feed；文档开头的空行据此丢弃）
        self._has_output = False

    def process(self, tokens: list[Token], ctx: RenderContext) -> list[Token]:
        if not tokens:
            return tokens
        return self._process_inner(tokens)

    def _process_inner(self, tokens: list[Token]) -> list[Token]:
        result: list[Token] = []

        for token in tokens:
            curr = token.type

            # ── EMPTY_LINE：只计数，遇到下一个实际 Token 时决定是否发射 ──
            if curr is TokenType.EMPTY_LINE:
                self._empty_count += 1
                self._prev_type = curr
                continue

            # ── 从 EMPTY_LINE 切换到实际 Token：决定保留 / 丢弃 ──
            if self._empty_count > 0:
                if self._keep_blank_before(token):
                    # 文档开头不发射空行（首个内容 Token 之前）；文档已有内容
                    # 时保留 1 个（本批 result 为空但前批已产出时同样保留，
                    # 修复「chunk 边界落在空行后」时空行丢失）。
                    if result or self._has_output:
                        result.append(Token(TokenType.EMPTY_LINE))
                self._empty_count = 0
                self._prev_type = curr

            # ── PARAGRAPH 合并（仅相邻、其间无空行时）──
            if (curr is TokenType.PARAGRAPH and self._prev_type is TokenType.PARAGRAPH
                    and result and result[-1].type is TokenType.PARAGRAPH):
                # 合并到前一个 PARAGRAPH（软换行连接——两者之间原本没有空行
                # Token，用 "\n\n" 连接会凭空引入段落分隔、改变语义）
                prev_token = result[-1]
                prev_token.content += "\n" + token.content
                self._prev_type = curr
                self._has_output = True
                continue

            # ── 列表状态跟踪（按 depth + 列表族，而非布尔标志）──
            if curr is TokenType.LIST_ITEM:
                self._list_depth = token.meta.get("depth")
                self._list_family = self._family_of(token)
            elif curr is not TokenType.EMPTY_LINE:
                self._list_depth = None
                self._list_family = None

            # ── 普通 Token ──
            result.append(token)
            self._prev_type = curr
            self._has_output = True

        return result

    # ── 待发射空行（预览渲染用） ──────────────────────

    def pending_blank_tokens(self) -> list[Token]:
        """尚未发射的连续空行（已累积、等待下一个实际 Token 定性）。

        ★ 预览补空行：``AnsiStreamRenderer`` 的未闭合块预览经
        ``RecursiveDescentParser.peek_pending`` 产出，**不经过**本过滤器——
        流式期间「段落 / 块之间的分段空行」停留在本过滤器中（等下一个实际
        Token 才发射），预览若不自补，未闭合段落与上一块之间的空行在屏幕上
        缺失、提交瞬间才出现（视觉跳动 + 段落粘连）。文档尚未产出内容
        （``_has_output`` False，如空文档开头的空行）时不补。
        """
        if self._empty_count > 0 and self._has_output:
            return [Token(TokenType.EMPTY_LINE)]
        return []

    # ── 空行保留判定 ─────────────────────────────────

    def _keep_blank_before(self, token: Token) -> bool:
        """空行后的下一个 Token 是否保留（一个）空行分隔。

        非列表 Token（段落 / 标题 / 代码块 / 表格 / 引用 / 告示 / HTML …）
        一律保留——这是 Markdown 的分段语义（修复前段落前的空行被无条件
        丢弃，见模块 docstring）。

        列表 Token 按「是否同一列表内相邻项」判定：

          - ``continuation``（列表项内缩进续段，如 ``- a`` + 空行 + ``  第二段``）
            → 保留（列表项内部的段落分隔）；
          - 无上一列表（新列表开始）/ 层级回退（回到外层列表）→ 保留；
          - 层级更深（子列表）→ 丢弃（同一列表树，``- a`` + 空行 + ``  - b``）；
          - 同级：同列表族 → 丢弃（紧凑列表）；列表族不同（有序 ↔ 无序、
            ``1.`` ↔ ``1)``）→ **保留**（这是两个不同的列表）。
        """
        if token.type is not TokenType.LIST_ITEM:
            return True
        meta = token.meta or {}
        if meta.get("continuation"):
            return True
        depth = meta.get("depth")
        if depth is None or self._list_depth is None:
            return True
        if depth != self._list_depth:
            # 层级回退 → 新列表块（保留）；层级更深 → 子列表（同一列表树）
            return depth < self._list_depth
        return self._family_of(token) != self._list_family

    @staticmethod
    def _family_of(token: Token) -> tuple:
        """列表项的列表族：``("bullet",)`` / ``("ordered", 分隔符)``。

        CommonMark：有序列表与无序列表、``1.`` 与 ``1)`` 是不同列表——
        它们之间的空行必须保留（否则两个列表在渲染时被并成一个紧凑列表）。
        缺失该元数据（手工构造 Token）时统一归为无序族（退化为紧凑列表，
        与修复前的空行丢弃行为一致，不引入额外空行）。
        """
        meta = token.meta or {}
        if meta.get("bullet"):
            return ("bullet",)
        delimiter = meta.get("delimiter")
        if delimiter is None:
            return ("bullet",)
        return ("ordered", str(delimiter))
