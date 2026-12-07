"""应用主循环工具函数 — 从 app_loop.py 拆分

纯工具函数：消息列表过滤、队列操作、prefill 合并、退出保存。
"""

from __future__ import annotations

import asyncio
import logging

from ..chat_msgs import save_session, get_recover_cmd
from ..paths import CHAT_MSGS_DIR
from ..core.constants import DIM, RESET
from ..tui.events.consumers import publish_output

_logger = logging.getLogger(__name__)

# ── 常量 ──

# 重试哨兵 — 放入 MessageQueue 表示执行 session.retry()
_RETRY_SENTINEL = object()

# _put_and_wait 的**无进展告警间隔**（秒）——不再是「放弃本轮」的上限。
# 历史：该常量原名 _MSG_DONE_TIMEOUT，曾被当作「等待上限」，超时即认为本轮
# 已结束。那会让耗时超过 30s 的轮次被误判为完成（``chat.py -p`` 的长回答在
# 30 秒处被截断、UI 被拆掉、进程随后挂死）。现在该间隔只用于记一条「仍在
# 等待」的日志（不写界面，避免打断流式输出），等待本身持续到 ``msg_done``
# 置位或消费者任务退出为止。
_MSG_DONE_WARN_INTERVAL = 30.0

#: 兼容旧名（外部/测试可能引用）：含义已从「等待上限」变为「告警间隔」。
_MSG_DONE_TIMEOUT = _MSG_DONE_WARN_INTERVAL

#: 单次模式保存前等待标题生成的时长上限（秒）——让 ``chat.py -p`` 也能拿到
#: 模型标题（标题生成是异步辅助任务，进程退出会取消它）。
_SINGLE_TITLE_WAIT_SECONDS = 10.0


# ── 辅助函数 ──

def _non_system_messages(session) -> list[dict]:
    """返回非 system 角色的消息列表。"""
    return [m for m in session.messages if m.get('role') != 'system']


async def await_title_before_save(session) -> None:
    """保存会话前等待标题生成（单次模式；超时/失败保留回退标题）。

    交互模式在退出时直接保存（标题由 30s 周期保存/异步事件落盘）；单次模式
    回答完立即退出，若不等待，标题辅助请求会被进程退出取消，只能落到回退
    标题。等待上限 ``_SINGLE_TITLE_WAIT_SECONDS``，超时/失败均不阻断退出。
    """
    service = getattr(session, "title_service", None)
    if service is None:
        return
    try:
        await service.wait_for_revision(_SINGLE_TITLE_WAIT_SECONDS)
    except Exception:
        _logger.debug("等待会话标题生成失败（非关键）", exc_info=True)


def missing_model_profile_notice() -> str | None:
    """未配置任何模型档案时返回提示文案（已配置 → None）。

    LLM 访问参数（api_key / base_url / model / provider）唯一来源 = 模型
    档案；单次模式（``-p``）不具备交互配置入口，因此在发送首条消息前提示
    并退出，避免发出必然失败的请求。
    """
    try:
        from ..config.model_profiles import build_model_entries

        if build_model_entries():
            return None
    except Exception:
        _logger.debug("单次模式模型档案检查失败", exc_info=True)
        return None
    return (
        "未配置模型档案 —— 请先运行 `python chat.py` 并用 /models 新增："
        "① 选提供商 ② 填模型名 ③ 填 API 密钥"
    )


async def _put_and_wait(
    queue,
    msg: object,
    msg_done: asyncio.Event,
    *,
    warn_interval: float | None = _MSG_DONE_WARN_INTERVAL,
    watch_task: "asyncio.Task | None" = None,
) -> bool:
    """将消息放入队列并等待消费者**真正处理完成**，返回本轮是否完成。

    封装 ``queue.put()`` + 等待 ``msg_done`` + ``msg_done.clear()``。

    ★ 等待语义（2026-12-07 修复 ``-p`` 长回答被截断 / 进程挂死）：
      历史实现把 ``_MSG_DONE_TIMEOUT``（30s）当作**等待上限**，超时即返回、
      调用方（尤其单次模式 ``run_single``）把它当成「本轮已完成」——于是
      耗时超过 30s 的轮次会：提前保存并输出「再见」→ 停掉 ChatUI 渲染线程
      → 模型后续输出被丢弃（用户侧表现为「流式输出卡住」）→ 消费者仍在
      空转、``await consume_task`` 永久阻塞。
      现在超时**不放弃本轮**，也不再向界面输出任何提示（插入界面会打断
      流式输出），只在日志里记一条「仍在等待」；唯一的放弃条件是「消费者
      任务已退出」（``watch_task`` 完成而本轮未完成）——那说明已经没有
      消费者能处理后续消息，必须让调用方退出。

    Args:
        queue: 消息队列（``MessageQueue`` / 测试桩）。
        msg: 待处理消息（普通文本 / ``_RETRY_SENTINEL`` / 命令文本）。
        msg_done: 本轮完成信号（消费者在 ``finally`` 中置位）。
        warn_interval: 分段等待/日志限频间隔（秒）；``None`` / ``<=0`` 表示
            只按消费者任务状态返回。
        watch_task: 消费者任务（可选）。其结束而本轮未完成 → 返回 False。

    Returns:
        True — 本轮已完成（``msg_done`` 被消费者置位）；
        False — 消费者任务已退出而本轮未完成（队列已无消费者）。
    """
    await queue.put(msg)
    if msg_done.is_set():
        msg_done.clear()
        return True
    waiter = asyncio.ensure_future(msg_done.wait())
    interval = warn_interval if (warn_interval and warn_interval > 0) else None
    try:
        while True:
            # 竞态：消费者可能先 set 再退出——先看信号，再看任务状态。
            if msg_done.is_set():
                return True
            if watch_task is not None and watch_task.done():
                _logger.error("消息队列消费者已退出而本轮未完成（msg_done 未置位）")
                return False
            waiters: set = {waiter}
            watch = watch_task if watch_task is not None else None
            if watch is not None:
                waiters.add(watch)
            done, _ = await asyncio.wait(
                waiters, timeout=interval, return_when=asyncio.FIRST_COMPLETED,
            )
            if msg_done.is_set():
                return True
            if watch is not None and watch in done:
                # 消费者任务刚结束：再确认一次信号（收尾置位与任务结束几乎同时）
                return msg_done.is_set()
            if not done and interval is not None:
                # 无进展（interval 到期）：**只记日志，不写界面**。
                # 界面上插一行提示会打断流式输出（用户明确要求删除该提示）；
                # 等待继续，唯一的放弃条件是消费者任务退出。
                _logger.warning(
                    "本轮生成已超过 %.0fs 仍未完成，继续等待（消费者存活）",
                    interval,
                )
    finally:
        if not waiter.done():
            waiter.cancel()
            try:
                await waiter
            except (asyncio.CancelledError, Exception):
                _logger.debug("回收 msg_done 等待任务异常（忽略）", exc_info=True)
        msg_done.clear()


def _merge_prefill(state, session) -> str:
    """合并预填文本：将 LLM 生成期间捕获的用户键入与 state.prefill 合并。

    调用约定：
        state.prefill 可能已被调用方提前消费（例如通过
        ``EscapeMonitor.start(prefill=...)`` 提前设置了 prefill），此时
        state.prefill 已被清空，本函数读回空值，退化为仅清空
        ``session.captured_prefill`` 并返回空字符串。调用方（如
        ``wait_for_user_input``）据此跳过 ``set_prefill()`` 调用。"""
    prefill = state.prefill
    state.prefill = ""
    captured = session.captured_prefill
    if captured:
        captured = ''.join(c for c in captured if c.isprintable() or c in ('\n', '\t'))
        if captured:
            prefill = (captured + " " + prefill).strip() if prefill else captured
        session.captured_prefill = ''
    return prefill


async def _save_loop_snapshot(session, chat_ui=None) -> None:
    """保存 /loop 循环前后的对话快照（含会话日志快照）。"""
    non_system = _non_system_messages(session)
    if non_system:
        snapshot_log = getattr(session, "snapshot_session_log", None)
        session_log = snapshot_log() if callable(snapshot_log) else None
        sid = await asyncio.to_thread(
            save_session, session.messages, session.model,
            session_log=session_log,
        )
        filepath = CHAT_MSGS_DIR / f"{sid}.json"
        if chat_ui is not None:
            chat_ui.write_line(f"  {filepath.name}")
        else:
            publish_output(f"  {filepath.name}", level="raw")


def _exit_save_and_stop(session, chat_ui=None) -> None:
    """退出前保存会话并上屏恢复命令行 + 停止 EscapeMonitor。

    ★ 空会话（仅有 system 消息/全新对话）也必须输出告别信息——修复前此处
    以 ``if non_system:`` 守卫，无对话内容时什么都不打印（``_save_and_show_recover``
    内部的「再见」分支因此永远不可达），用户执行 ``exit`` 后屏幕上看不到
    任何退出提示。保存/恢复命令行由 ``_save_and_show_recover`` 内部判空处理
    （无内容时不调用 ``session.save()``），此处无条件调用即可。
    """
    try:
        _save_and_show_recover(session, chat_ui)
    except Exception:
        _logger.debug("退出前保存会话失败（非关键）")
    finally:
        # 退出前先做最终同步保存，再停止 30s 周期自动保存任务。
        try:
            session.stop_autosave()
        except Exception:
            _logger.debug("停止定时自动保存失败（非关键）", exc_info=True)
    from ..api.escape_monitor import stop_active_monitor
    stop_active_monitor()


def _emit_exit_note(note: str, chat_ui) -> None:
    """输出退出提示（TUI：界面内容下方一行；无 UI：raw 输出）。

    ★ 2026-10-20（用户需求：退出时在所有 TUI 下面一行打印「再见 / 恢复」，
    不再清屏）：TUI 路径改为 ``chat_ui.set_exit_note(note)``——文本交给
    InkSession，在 ``stop()``（渲染线程结束后）输出到全部界面内容的下方
    一行，且不清屏。修复前经 ``write_line`` 作为内容行写进 TUI，随后被
    退出清理覆盖（用户看不到提示）。旧实现/测试桩无 ``set_exit_note`` 时
    回退 ``write_line``（保留原行为）。
    """
    if chat_ui is not None:
        setter = getattr(chat_ui, "set_exit_note", None)
        if callable(setter):
            setter(note)
            return
        chat_ui.write_line(f"\n{note}")
        return
    publish_output(f"\n{note}", level="raw")


def _save_and_show_recover(session, chat_ui=None):
    """保存对话并输出恢复命令"""
    non_system_msgs = _non_system_messages(session)
    if not non_system_msgs:
        _emit_exit_note(f"{DIM}再见{RESET}", chat_ui)
        return

    sid = session.save()
    if sid:
        note = f"{DIM}再见   恢复: {get_recover_cmd(sid)}{RESET}"
    else:
        note = f"{DIM}再见{RESET}"
    _emit_exit_note(note, chat_ui)
