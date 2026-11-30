"""前向引用结构检测 — 流式 markdown 收尾重渲染的共享判据。

流式增量渲染在**标记出现时**就产出该处行（并随增量提交进入块行缓冲），而
下列结构的内容取决于其**之后**的文本：

  - ``[TOC]`` 目录标记：目录内容 = 其之后的全部标题（流式时尚未解析，目录
    恒为空/不完整）；
  - 参考式链接定义 ``[id]: url``：定义通常位于引用之后（引用先渲染为
    ``[?id]`` 占位）。

流式渲染器无法预知未来文本，因此只有持有源文本的调用方在**收尾时**按完整
源文本整块重渲染，才能与一次性渲染一致。本模块是该判据的唯一真源：

  - 主内容通道：``AppModel._needs_final_rerender``（块关闭时重渲染）；
  - 工具卡 markdown 正文：``_ToolOutputMixin._finalize_tool_md``（工具关闭
    时重渲染，修复前工具卡正文永久停留 ``[?id]`` 占位）。

判据口径与解析器识别口径一致：``[TOC]`` / ``[[TOC]]`` 整行标记（大小写不
敏感），参考式链接定义行（排除脚注 ``[^id]`` 与注释 ``[//]``）；容器前缀
（引用块 ``>`` 序列）内的标记同样命中——修复前只认行首，引用块内的定义不
触发重渲染。
"""

from __future__ import annotations

import re

#: 容器前缀（引用块 ``>`` 序列）——前向引用结构可能出现在引用块内
#: （``> > [TOC]``、``> [1]: url``）。
CONTAINER_PREFIX = r"(?:[ \t]*>[ \t]*)*"

#: 前向引用结构正则（多行，命中任意一处即需收尾重渲染）。
FORWARD_REF_RE = re.compile(
    r"(?m)"
    rf"^{CONTAINER_PREFIX}[ \t]*\[\[?[Tt][Oo][Cc]\]\]?[ \t]*$"  # [TOC] / [[TOC]]
    rf"|^{CONTAINER_PREFIX}[ \t]{{0,3}}\[(?!\^|//)[^\]]*\]:[ \t]*\S"  # 参考式链接定义
)


def needs_final_rerender(source: str) -> bool:
    """源文本是否含「只能在拿到完整文本后才渲染正确」的前向引用结构。

    脚注 ``[^id]`` **不**在此列：编号按首次出现顺序（定义经预扫描先入序）
    在流式期间即正确，文末附录在 ``close()`` 由 ``fn_map`` 生成；纳入只会让
    代码块里的正则字符组 ``[^...]`` 触发无谓的整块重渲染。
    """
    if not source:
        return False
    return bool(FORWARD_REF_RE.search(source))


__all__ = ["CONTAINER_PREFIX", "FORWARD_REF_RE", "needs_final_rerender"]
