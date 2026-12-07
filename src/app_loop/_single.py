"""单次模式 — 从 app_loop.py 拆分

``chat.py -p`` 单次问答模式的兼容入口。实际运行由
``InteractiveLoop.run_single`` 承担：与交互模式共用完整 UI 与输入接线
（EscapeMonitor、特殊键、补全、echo 回调），因此生成期间底部框与正常打开
一致地显示和操作——可输入文字并按 Enter 排队、Esc 中断、Ctrl+G 外部编辑、
Ctrl+D 退出、Tab 补全等。

语义保持「单次问答后退出」：生成期间排队（Enter 提交）的输入在本轮结束后
继续逐条处理；没有排队输入时立即保存并退出，脚本调用不会挂起。

首屏顺序：先显示「> Chat · 单次模式」标题行 + 分隔线，再显示用户消息
（首条 prompt 与生成期间排队提交的输入）与 AI 回答。
"""

from __future__ import annotations

from ._agent_factory import _make_event_agent  # noqa: F401 — 兼容 re-export


async def run_single_mode_async(prompt_text):
    """单次对话模式（异步版）：输入一句话，回答后（无排队输入）退出。"""
    from ._loop import InteractiveLoop

    await InteractiveLoop().run_single(prompt_text)


__all__ = [
    "run_single_mode_async",
    # 兼容面：app_loop/__init__ 经本模块 re-export _make_event_agent
    "_make_event_agent",
]
