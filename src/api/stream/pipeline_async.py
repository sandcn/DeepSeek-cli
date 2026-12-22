"""Async 流式处理 Pipeline — 基于 asyncio 的非阻塞 SSE 流解析

与同步版 pipeline.py 接口对等，但：
- 使用 async for 替代 sync for
- 使用 asyncio.Event 替代 threading.Event
- 使用 asyncio.Queue 替代 queue.Queue
- 使用 asyncio.sleep 替代 time.sleep
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from typing import AsyncIterator

from ..events import publish_event
from ..client_async import (
    chat_completions_async, chat_completions_async_anthropic,
    chat_completions_async_responses, _CONNECTION_ERRORS,
)
from ..errors import EmptyResponseError, describe_incomplete_reason
from ..tokens import estimate_tokens
from ..interrupt_async import is_interrupted_async
from ..stats import (
    accumulate_usage, set_stream_speed,
    _notify_stream_started,
    _notify_stream_ended,
    _notify_stream_progress,
)
from ..stream_parse import convert_tool_calls_map_with_status, full_args_str
from .context import StreamContext
from .registry import resolved_stream_handler
from ...core.constants import YELLOW, RESET
from ...core.events.publish import publish_output
from ..._unicode_text import sanitize_surrogates, sanitize_surrogates_deep

_logger = logging.getLogger(__name__)

#: 流空闲超时（秒）：推理模型思考阶段可能长时间无可见 token，120s 会把
#: 深度思考中途掐断（随后被当作空响应重发）；放宽到 300s（与流式 HTTP
#: 读超时同量级），中断轮询仍每 0.1s 响应 ESC。
_STREAM_IDLE_TIMEOUT = 300.0
#: 中断轮询间隔（秒）——等待 SSE 下一块数据期间，以该间隔检查全局中断信号
#: （threading.Event，跨线程/跨事件循环）；中断到达即取消「取块」任务，使
#: 用户在 SSE 无数据（流卡住）时按 ESC/Ctrl+C 也能立即结束迭代，而不必等
#: 120s 空闲超时或下一块数据到达（响应延迟 ≤ 本间隔）。
_INTERRUPT_POLL_INTERVAL = 0.1
_INTERRUPTED_MSG = f"\n{YELLOW}  ● 已中断{RESET}"
_INTERRUPTED_MSG_TEXT = "(已中断)"


def _discard_task(task: "asyncio.Future | None") -> None:
    """取消并回收 asyncio 任务（**不 await**，避免取消信号纠缠）。

    直接 ``await`` 一个刚被取消的任务，会在当前协程自身也处于取消中时把
    ``CancelledError`` 混淆传播；改用 done 回调取出结果（含 CancelledError），
    既回收任务（避免「Task was destroyed but it is pending」），又保持调用方
    的取消语义不被干扰。
    """
    if task is None or task.done():
        if task is not None and not task.cancelled():
            try:
                task.exception()
            except Exception:
                _logger.debug("忽略异常（best-effort 路径）", exc_info=True)
        return

    def _consume(t: "asyncio.Future") -> None:
        if t.cancelled():
            return
        try:
            t.exception()
        except Exception:
            _logger.debug("忽略异常（best-effort 路径）", exc_info=True)

    task.cancel()
    task.add_done_callback(_consume)


async def _watch_interrupt_and_cancel(task: "asyncio.Future") -> None:
    """轮询全局中断标志；置位时取消正在等待的「取块」任务。

    全局中断信号是 ``threading.Event``（可被 render 线程等任意线程置位），
    无法被 asyncio 直接等待；本协程以 ``_INTERRUPT_POLL_INTERVAL`` 间隔轮询，
    中断到达即取消 ``task``（``response_iter.__anext__()`` 的任务），使外层
    ``asyncio.wait_for`` 立即以 CancelledError 返回——SSE 无数据（流卡住）时
    用户按 ESC/Ctrl+C 也能即时结束迭代。

    由 ``_interruptible_iter_async`` 每轮取块时启动，随其 finally 回收。

    注：经模块全局名 ``is_interrupted_async`` 调用（而非闭包捕获），
    保持测试 ``monkeypatch.setattr(pa, "is_interrupted_async", ...)`` 可拦截。
    """
    while not task.done():
        if await is_interrupted_async():
            task.cancel()
            return
        await asyncio.sleep(_INTERRUPT_POLL_INTERVAL)


async def _interruptible_iter_async(
    response_iter: AsyncIterator[dict],
    ctx: StreamContext,
) -> AsyncIterator[dict]:
    """将 async generator 包装为可中断 + 带空闲超时的 async generator。

    相比于同步版的 threading + queue 方案，asyncio 版本：
    - 无需额外线程，直接 await 上游迭代
    - 通过 asyncio.sleep(0) 让出控制权给 Event Loop
    - 每次迭代后检查中断标志

    ★ 中断即时性（ESC/Ctrl+C 响应）：等待下一块数据时并行启动
    ``_watch_interrupt_and_cancel``（按 ``_INTERRUPT_POLL_INTERVAL`` 轮询全局
    中断信号）——中断到达即取消「取块」任务，外层 ``asyncio.wait_for`` 随
    即抛 ``CancelledError``，本次迭代立即结束。修复前中断检查只在每个 chunk
    之间进行，SSE 流卡住（无新数据）时用户按 ESC 后最长 120s 才响应。
    超时语义不变：单次等待下一块超过 ``_STREAM_IDLE_TIMEOUT`` 才抛
    ``StreamIdleTimeoutError``。

    try/finally 显式清理 response_iter（而非 aclosing()），从而在
    finally 块中消化清理期间的异常，防止它们与传播中的 GeneratorExit
    组合成 BaseExceptionGroup（Python 3.11+），确保 async for 的
    aclose() 能正确识别生成器已关闭。

    使用 while 循环 + 手动 __anext__() 替代 async for，从而可以给每次
    迭代设置等待超时。当 SSE 流因网络问题卡住时，
    抛出 StreamIdleTimeoutError（继承自 TimeoutError），由上游的
    _retry_api_call_async 重试机制自动捕获并重试。
    """
    try:
        while True:
            if await is_interrupted_async():
                return
            anext_task = asyncio.ensure_future(response_iter.__anext__())
            watcher = asyncio.ensure_future(
                _watch_interrupt_and_cancel(anext_task),
            )
            try:
                chunk = await asyncio.wait_for(
                    anext_task, timeout=_STREAM_IDLE_TIMEOUT,
                )
            except asyncio.CancelledError:
                # 取块任务被 watcher 取消 = 中断信号到达（全局标志已置位）
                # → 结束迭代；否则为外部取消（当前协程被取消）→ 向上传播，
                # 交由本方法外层的 CancelledError 分支降级处理。
                if await is_interrupted_async():
                    return
                raise
            except asyncio.TimeoutError:
                # asyncio.TimeoutError 在 Python 3.11+ 等价于内置 TimeoutError，
                # StreamIdleTimeoutError 继承自 TimeoutError，会被上游重试机制捕获。
                # wait_for 超时时已取消并回收取块任务（生成器已关闭），此处无需
                # 额外清理。
                raise StreamIdleTimeoutError(
                    f"流空闲超时: {_STREAM_IDLE_TIMEOUT:.0f}秒内未收到新数据"
                )
            except StopAsyncIteration:
                return  # 流正常结束
            finally:
                _discard_task(watcher)

            if await is_interrupted_async():
                return
            yield chunk
            # 每次 yield 后让出事件循环，给中断信号处理机会
            await asyncio.sleep(0)
    except asyncio.CancelledError:
        # ★ 区分两类取消（2026-12-07 修复 ``-p`` 退出挂死）：
        #   - 用户中断（ESC / Ctrl+C 置位全局中断标志）：保持既有降级语义
        #     ——把 CancelledError 降级为正常结束，由 process() 收尾并保留已
        #     生成的部分内容（避免 asyncio 在 Task._step() 的 else 分支对
        #     尚未消耗的 _must_cancel 重新抛出，导致 process() 的 finally
        #     （_cleanup_display）执行途中被中断）；
        #   - 外部取消（进程退出 / 消息队列消费者任务被 cancel）：**必须向上
        #     传播**。修复前一律降级 return，取消被吞掉后消费循环照常继续，
        #     退出时 ``await consume_task`` 永久阻塞。
        if not await is_interrupted_async():
            _logger.debug("_interruptible_iter_async 被外部取消，向上传播")
            raise
        _logger.debug("_interruptible_iter_async 用户中断，结束迭代")
        ctx.task_cancelled = True  # 标记 task 被取消
        # ★ 清理统一交给 finally（对已关闭 async generator 幂等安全）——
        #   except 内不再显式 aclose，避免双重关闭冗余调用。
        return
    except StreamIdleTimeoutError:
        # 空闲超时/连接错误是预期可重试条件：降级为 WARNING 而非 ERROR，
        # 避免每轮重试刷出完整 traceback。交由上游 retry_api_call_async
        # 重试（默认最多 10 次）。
        _logger.warning("流空闲超时（%d秒内未收到新数据），交由重试层重试", _STREAM_IDLE_TIMEOUT)
        raise
    except _CONNECTION_ERRORS as e:
        _logger.warning("流式连接错误：%s，交由重试层重试", e)
        raise
    except Exception as e:
        # ★ 兜底：一律降级为 WARNING 而非 ERROR。上游 retry_api_call_async
        # 会重试（最多 10 次）并以 exc_info=True 记录完整 traceback；
        # 重试耗尽后 Pipeline 会以 ERROR 级别记录最终异常。此处避免
        # 每轮重试都刷出 ERROR + 完整 traceback。
        _logger.warning("Async stream iteration error: %s", e)
        raise
    finally:
        # 替代 aclosing()：显式清理 response_iter。
        # 消化清理期间的 CancelledError / StopAsyncIteration / Exception，
        # 防止它们与传播中的 GeneratorExit（由 async for 的 aclose() 注入）
        # 组合成 BaseExceptionGroup（Python 3.11+），
        # 导致 GeneratorExit 无法被 asyncio 识别为该生成器已正常关闭。
        # （每轮取块的中断监视协程已在循环内 finally 回收，见 _discard_task。）
        try:
            await response_iter.aclose()
        except (asyncio.CancelledError, Exception):
            _logger.debug("忽略异常（best-effort 路径）", exc_info=True)


def _extract_cancelled(exc: BaseException | None):
    """检查异常是否自身为 CancelledError 或 ExceptionGroup 中包含 CancelledError。"""
    if exc is None:
        return False
    if isinstance(exc, asyncio.CancelledError):
        return True
    subgroup = getattr(exc, "subgroup", None)
    if subgroup is not None:
        return subgroup(asyncio.CancelledError) is not None
    return False


def is_empty_stream_result(ctx: StreamContext) -> bool:
    """本流是否**完全无产出**（无正文、无推理、无工具调用）。

    与 ``AsyncStreamPipeline._build_result`` 落占位文本「(无内容)」的判定同源
    （``not content and not reasoning and not tool_calls_map``）——此处基于各
    handler 累积的**原始状态**判断，避免依赖占位字符串本身。

    中断路径（ESC / 工具参数接收中断 / task 取消）不算空响应：那些路径下
    ``_build_result`` 会给出「(已中断」语义的正文，属于**有效**结果。

    ``response.failed`` / ``response.incomplete`` 同样不算空响应：它们是
    **确定性的失败 / 截断**，``_build_result`` 会落明确的失败 / 截断提示；
    若当作空响应抛 ``EmptyResponseError``，交互主对话会按「空响应」无限
    重发一个注定失败/被截断的请求。
    """
    if ctx.esc_interrupted or ctx.tracker.interrupted or ctx.task_cancelled:
        return False
    if ctx.stream_failed or ctx.stream_incomplete:
        return False
    return not (ctx.content_full or ctx.reasoning_full or ctx.tool_calls_map)


def _raise_if_empty_stream(ctx: StreamContext) -> None:
    """流式调用**完全无产出**时抛 ``EmptyResponseError``（可重试瞬时错误）。

    空响应不是合法回答：静默落占位文本会让本轮"无声结束"，用户必须手动
    「继续」。抛出后由 ``retry_api_call_async`` 原样重发该请求——此时尚未
    渲染任何内容（无 chunk 上屏、无工具调用），重启流幂等安全；重试用尽后
    返回可读错误文本，而不是静默占位。

    ``process()`` 的 finally 已执行 ``_cleanup_display``（空流下为无副作用
    收尾），故重试无需重复清理。
    """
    if is_empty_stream_result(ctx):
        raise EmptyResponseError()


class StreamIdleTimeoutError(TimeoutError):
    pass


class AsyncStreamPipeline:
    """Async 流式处理 Pipeline — 协调各 handler 处理 chunk。"""

    def __init__(self):
        # 「一切皆插件」：四个内置处理器经流式处理器注册表解析（清单独立条目，
        # 可被 Profile/Patch/Overlay 覆盖或禁用）；缺席时回退空处理器（保留
        # 核心累积/状态，禁用副作用），保证流不中断。
        self._reasoning_handler = resolved_stream_handler("reasoning")
        self._content_handler = resolved_stream_handler("content")
        self._tool_calls_handler = resolved_stream_handler("tool_calls")
        self._speed_handler = resolved_stream_handler("speed")

    async def process(
        self,
        ctx: StreamContext,
        response_iter: AsyncIterator[dict],
        silent: bool,
    ) -> tuple:
        """处理完整的异步流式响应流。

        Args:
            ctx: StreamContext（共享状态）
            response_iter: 异步流式响应迭代器
            silent: 静默模式

        Returns:
            (reasoning_content, content, usage, tool_calls)
        """
        _last_progress = 0.0
        _PROGRESS_INTERVAL = 0.1  # 100ms = 10次/秒
        try:
            async for chunk in _interruptible_iter_async(response_iter, ctx):
                # task_cancelled 降级路径：_interruptible_iter_async 捕获到
                # CancelledError 后标记 ctx.task_cancelled 并 return 结束迭代，
                # process() 的 for 循环自然结束。此处的检查主要是兜底，
                # 确保 task_cancelled 标记被正确处理。
                if ctx.task_cancelled or await is_interrupted_async():
                    ctx.esc_interrupted = True
                    if not silent:
                        publish_output(_INTERRUPTED_MSG, level="raw")
                    break

                # ── 流式进度刷新：10次/秒 ──
                now = time.perf_counter()
                if now - _last_progress >= _PROGRESS_INTERVAL:
                    _last_progress = now
                    # 注（review 说明）：与 SpeedHandler.try_update 内的
                    # _notify_stream_progress（≈0.5s 间隔）为**双重通知**——
                    # 下游按需消费（进度 UI 用 0.1s 粒度、速度统计用 0.5s
                    # 粒度），回调内不假设调用频率，幂等安全。
                    _notify_stream_progress()
                    # ★ 上下文百分比实时刷新（2026-08-19 用户需求）：每 ~0.1s
                    #   把当前流式输出的上下文增量（ctx.streamed_output_tokens，
                    #   content + 工具调用参数的整体估算——与消息追加后
                    #   MessageStatsCache 同口径）写入全局并触发活跃
                    #   ContextManager.refresh_usage() 重算——AI 生成时行首
                    #   ``main · N%`` 随输出（含工具参数）实时上升且结束后不
                    #   回落跳变（缓存有效时 O(1)）。延迟导入避免 api→core
                    #   模块加载期循环依赖（项目既有模式：core 依赖 api，api
                    #   侧延迟引用）；SubAgent（label="agent-N"）由函数内部跳过。
                    try:
                        from ._usage_hook import notify_streaming_usage
                        notify_streaming_usage(ctx.streamed_output_tokens, ctx.label)
                    except Exception:
                        _logger.debug("实时刷新上下文使用率失败", exc_info=True)

                # 处理 usage
                # ★ 统一增量结构（Anthropic / Responses）先归一化为
                #   Chat Completions 形状，否则下面的 choices 判空会把思考 /
                #   回答 / 工具调用全部跳过（「切换 Responses 后无输出」根因）。
                chunk = _normalize_stream_chunk(chunk)
                if chunk.get("stream_status") == "incomplete":
                    ctx.stream_incomplete = True
                    reason = str(chunk.get("incomplete_reason") or "")
                    if reason:
                        ctx.stream_incomplete_reason = reason
                # ★ Responses 终态回退（2026-12）：网关只发 ``output_text.done``
                #   / ``response.completed``（不发 delta），或末尾 delta 丢失时，
                #   用最终文本 / 参数「补差」——此前这些事件被完全忽略，整段
                #   回答丢失并退化成无限空响应重试。
                if chunk.get("final_content"):
                    self._apply_final_content(ctx, str(chunk["final_content"]))
                if chunk.get("final_reasoning"):
                    self._apply_final_reasoning(ctx, str(chunk["final_reasoning"]))
                if chunk.get("final_tool_calls"):
                    self._apply_final_tool_calls(ctx, chunk["final_tool_calls"])
                self._handle_usage(ctx, chunk)

                choices = chunk.get("choices")
                if not choices:
                    continue
                try:
                    first = choices[0]
                except (IndexError, TypeError):
                    continue

                # finish_reason=length / content_filter：确定性截断 / 过滤，
                # 标记 incomplete（_build_result 会丢弃残缺工具调用并给出明确
                # 提示；is_empty_stream_result 不把它当空响应重试）。
                finish_reason = (
                    first.get("finish_reason") if isinstance(first, dict) else None
                )
                if finish_reason in ("length", "content_filter"):
                    ctx.stream_incomplete = True
                    if not ctx.stream_incomplete_reason:
                        ctx.stream_incomplete_reason = (
                            "max_output_tokens"
                            if finish_reason == "length"
                            else "content_filter"
                        )

                delta = first.get("delta", {}) if isinstance(first, dict) else {}
                if not delta:
                    continue

                # reasoning_content
                rc = delta.get("reasoning_content")
                if rc and ctx.is_reasoning:
                    # handler 内做字符分类增量估算（整体口径，避免逐 delta 高估）
                    self._reasoning_handler.handle(ctx, rc)
                    self._speed_handler.try_update(ctx)

                # content / refusal（模型明确拒绝，与正文同等呈现——否则会
                # 被当作空响应无限重发）
                dc = delta.get("content") or delta.get("refusal")
                if dc:
                    # 🔥 在 content 首次出现（推理→内容过渡）前，先 flush reasoning 缓冲区，
                    # 确保最后几 tok 推理内容在 PhaseDoneEvent("reasoning") 之前发出。
                    if ctx.is_reasoning:
                        self._reasoning_handler.flush(ctx.label)
                    self._content_handler.handle(ctx, dc)
                    self._speed_handler.try_update(ctx)

                # tool_calls
                dtc = delta.get("tool_calls")
                if dtc:
                    # 🔥 修复：先刷新 reasoning/content 缓冲区，确保最后几 tok
                    # 在 PhaseDoneEvent("content") 之前作为 ContentChunkEvent/
                    # ReasoningChunkEvent 发出，避免前端收到顺序颠倒导致最后
                    # 几个 token"丢失"（实际是还在缓冲区没 flush）。
                    self._content_handler.flush(ctx.label)
                    self._reasoning_handler.flush(ctx.label)
                    # 🔥 推理→工具调用过渡：发布 PhaseDoneEvent("reasoning")，
                    # 确保 ChatUI 在工具 spinner 输出之前关闭/刷新推理渲染器。
                    # 此前仅在 content.py 首次 content 到达时发布，遗漏了
                    #「思考→直接工具调用（无 content）」路径，导致思考内容
                    # 延迟渲染，工具输出先于思考内容到达终端。
                    if ctx.is_reasoning:
                        ctx.is_reasoning = False
                        # 🔥 发布 PhaseDoneEvent("reasoning")（去重助手：每流恰一次）
                        ctx.publish_phase_done_once("reasoning")
                    await self._tool_calls_handler.handle(ctx, dtc)
                    # ★ 2026-08-16 修复（多轮工具循环「最后一行不显示」）：
                    #   工具调用后模型将继续输出新一轮内容（新一轮推理/回答）。
                    #   阶段完成标志（phase_done_*_sent）重置为 False——否则
                    #   新一轮内容结束时 ``_cleanup_display`` 的
                    #   ``publish_phase_done_once`` 因「每流至多一次」去重跳过，
                    #   close_reasoning/close_content 不会再次执行，新一轮内容
                    #   尾部（最后一行无换行符）滞留在解析器缓冲永不渲染。
                    #   ★ 工具调用前的当前阶段已完成（reasoning done 已发布、
                    #     content done 由 tool_calls_handler 按 content_full
                    #     发布）——重置只影响「工具调用后」的新一轮，不破坏
                    #   当前阶段关闭（关闭幂等，重复发布无害）。
                    # ★ 2026-08-19 修复（review P1：新一轮推理被静默丢弃）：
                    #   同时把 is_reasoning 重置为 True——DeepSeek 推理模型
                    #   多轮工具循环每轮均输出 thinking；修复前 is_reasoning
                    #   在首次工具调用被置 False 后不再复位，新一轮
                    #   reasoning_content chunk 命中 ``if rc and ctx.is_reasoning``
                    #   为 False → 推理内容不累积/不渲染/不发布 done。
                    #   重置后新一轮推理正常接收；若新一轮直接 content（无
                    #   推理），content.py 首次 content 到达时发布 reasoning
                    #   done（sent 已重置，幂等无害）。
                    ctx.is_reasoning = True
                    ctx.phase_done_reasoning_sent = False
                    ctx.phase_done_content_sent = False
                    self._speed_handler.try_update(ctx)
                    continue

                # 无匹配字段
                self._speed_handler.try_update(ctx)

            if not ctx.esc_interrupted and (ctx.task_cancelled or await is_interrupted_async()):
                ctx.esc_interrupted = True
                if not silent:
                    publish_output(_INTERRUPTED_MSG, level="raw")
        finally:
            self._speed_handler.final_update(ctx)
            await self._cleanup_display(ctx)

        return self._build_result(ctx)

    # ── Responses 终态回退（补差 / 替换，不覆盖已渲染内容） ──────

    def _apply_final_content(self, ctx: StreamContext, text: str) -> None:
        """用最终文本补齐 content（幂等）。

        三种情况：

        - 尚无内容（网关只发 ``output_text.done`` / ``response.completed``）：
          作为一次完整增量交给 ContentHandler（累积 + 渲染）；
        - 已有内容且最终文本以其为前缀（末尾 delta 丢失）：只补差量；
        - 已有内容但最终文本不一致（网关重排 / 清洗）：不覆盖已渲染内容
          （覆盖会造成重复或倒退渲染）。
        """
        if not text:
            return
        current = ctx.content_full
        if not current:
            extra = text
        elif text.startswith(current):
            extra = text[len(current):]
        else:
            return
        if extra:
            self._content_handler.handle(ctx, extra)

    def _apply_final_reasoning(self, ctx: StreamContext, text: str) -> None:
        """用最终推理文本补齐 reasoning（与 content 同一补差口径）。"""
        if not text:
            return
        current = ctx.reasoning_full
        if not current:
            extra = text
        elif text.startswith(current):
            extra = text[len(current):]
        else:
            return
        if extra:
            self._reasoning_handler.handle(ctx, extra)

    def _apply_final_tool_calls(self, ctx: StreamContext, calls) -> None:
        """用终态 ``function_call`` item 校正工具参数（替换而非追加）。

        终态参数是完整 JSON 字符串：若与流式累积不同（delta 丢失、解析半截、
        added 重复），以终态为准**替换**累积片段——避免 ``_args_parts`` 里
        残留半截内容导致 ``json_repair`` 修出错误参数。
        """
        for item in calls or []:
            if not isinstance(item, dict):
                continue
            index = item.get("index")
            if not isinstance(index, int):
                continue
            full = str(item.get("arguments") or "")
            entry = ctx.tool_calls_map.get(index)
            if entry is None:
                entry = {
                    "id": str(item.get("id") or ""),
                    "name": str(item.get("name") or ""),
                    "arguments": "",
                    "_stream_label": str(item.get("id") or "") or f"auto_{index}",
                }
                ctx.tool_calls_map[index] = entry
            if full and full != full_args_str(entry):
                entry["_args_parts"] = [full]
                entry["arguments"] = ""
                entry["_args_preview"] = full[:200]
                entry.pop("args_complete", None)
            name = str(item.get("name") or "")
            if name:
                entry["name"] = name
            call_id = str(item.get("id") or "")
            if call_id:
                entry["id"] = call_id
                entry["_stream_label"] = call_id
        # delta 先于 output_item.added 到达时参数会聚合在 -1；终态参数与之
        # 前缀一致说明是同一工具，删除该聚合残留，避免同一工具被执行两次
        # （若参数不一致——多个工具混在 -1——保留，最终解析失败交重试层）。
        orphan = ctx.tool_calls_map.get(-1)
        if orphan is not None:
            orphan_args = full_args_str(orphan)
            for item in calls or []:
                if not isinstance(item, dict):
                    continue
                full = str(item.get("arguments") or "")
                if orphan_args and full and _same_tool_arguments(orphan_args, full):
                    ctx.tool_calls_map.pop(-1, None)
                    break

    def _handle_usage(self, ctx: StreamContext, chunk: dict) -> None:
        """处理 usage chunk — 以真实值覆盖估计值。"""
        chunk_usage = chunk.get("usage")
        if chunk_usage and not ctx.usage_accumulated:
            # 兼容两种 usage 格式：
            # - 原始 OpenAI/DeepSeek 格式：prompt_tokens / completion_tokens +
            #   prompt_cache_hit_tokens / prompt_cache_miss_tokens
            # - 统一格式（Anthropic 转换层 / parse_response 产物）：input / output +
            #   input_cache_hit / input_cache_miss
            if "prompt_tokens" in chunk_usage or "completion_tokens" in chunk_usage:
                real_input = chunk_usage.get("prompt_tokens", 0)
                real_output = chunk_usage.get("completion_tokens", 0)
                from ..adapters.base import _extract_cache_usage
                real_hit, real_miss = _extract_cache_usage(chunk_usage)
            else:
                real_input = chunk_usage.get("input", 0)
                real_output = chunk_usage.get("output", 0)
                real_hit = chunk_usage.get("input_cache_hit", 0)
                real_miss = chunk_usage.get("input_cache_miss", 0)
            ctx.usage["input"] = real_input
            ctx.usage["output"] = real_output
            ctx.usage["input_cache_hit"] = real_hit
            ctx.usage["input_cache_miss"] = real_miss

            # ★ 真实输入 token 校准上下文使用率（2026-10「main 上下文百分比
            #   统计不准」修复）：把服务端 prompt_tokens（含系统提词 + 工具
            #   列表 + 本次请求全部消息 + 模板开销）交给 core 作为权威基线——
            #   模式行 ``main · N%`` 不再依赖纯估算，偏差显著收敛。经钩子
            #   回调（延迟导入避免 api→core 循环依赖）；SubAgent label 由
            #   core 侧跳过（其输入占用 SubAgent 独立上下文）。
            try:
                from ._usage_hook import notify_prompt_usage
                notify_prompt_usage(real_input, ctx.label)
            except Exception:
                _logger.debug("真实 prompt token 校准上下文使用率失败", exc_info=True)

            # SpeedHandler.try_update() 已在流式过程中累积了估计的
            # output token。此处以真实值直接覆盖，确保统计准确。
            # 修正值 = 真实值 - 估计值；合并为单次 accumulate_usage：
            # input += real_input，output += correction，
            # calls 恰 +1（对应一次真实 API 调用）。
            # 此前 split 为两次调用导致 calls 多计 1 次（/usage 调用次数虚高）。
            estimated_output = ctx.last_live_est
            correction = real_output - estimated_output
            # ★ 已用真实值修正会话 output；后续若仍有输出，SpeedHandler 以
            #   last_live_est 为基准只算新增（不再重复累积整段）。
            ctx.last_live_est = ctx.token_estimate
            # ★ 标记最终 usage 已接收，后续 SpeedHandler 跳过重复累积
            ctx.final_usage_received = True
            accumulate_usage(
                {
                    "input": real_input,
                    "output": correction,
                    "input_cache_hit": real_hit,
                    "input_cache_miss": real_miss,
                },
                label=ctx.label,
                model=ctx.model,
            )
            # ★ 状态栏「总tok」/速度分子同样以真实 output 修正——修复前流式
            #   路径只累加逐 delta 估算（高估且不修正），非流式路径累加真实
            #   output，两路径口径不一致。
            ctx.apply_real_usage(real_output)
            ctx.usage_accumulated = True

    def _build_result(self, ctx: StreamContext) -> tuple:
        """构建最终返回结果（与同步版逻辑一致）。

        ★ 修复（2026-10）：结果文本可能含**孤立 UTF-16 代理项**（模型服务端
        把 emoji 的代理对拆到两帧、上游损坏转义等）——该码点无法以 UTF-8
        编码，会让上层消息追加、会话自动保存、下一次请求序列化抛
        ``UnicodeEncodeError: surrogates not allowed``。返回前统一清洗：
        被拆到两帧的代理对在拼接后的全文里已相邻 → 还原为完整 emoji，其余
        孤立代理项替换为 U+FFFD。
        """
        reasoning = sanitize_surrogates(ctx.reasoning_full)
        content = sanitize_surrogates(ctx.content_full)

        ctx.usage["tool_parse_elapsed"] = ctx.tracker.elapsed

        if ctx.esc_interrupted:
            if not content:
                content = _INTERRUPTED_MSG_TEXT
            elif _INTERRUPTED_MSG_TEXT not in content:
                content += f" ({_INTERRUPTED_MSG_TEXT})"
            # ★ 修复：中断时丢弃不完整的工具调用，避免下游执行损坏的 tool_calls
            ctx.usage.pop("_parse_failed_ids", None)
            return reasoning, content, ctx.usage, []

        if ctx.tracker.interrupted:
            if not content:
                content = _INTERRUPTED_MSG_TEXT
            elif _INTERRUPTED_MSG_TEXT not in content:
                content += f" ({_INTERRUPTED_MSG_TEXT})"
            # ★ 修复：tracker.interrupted（工具参数接收中断）时，
            # tool_calls_map 中的 arguments 可能是不完整的 JSON 片段，
            # convert_tool_calls_map 中的 json_loads_safe 可能返回
            # 部分解析结果，导致下游执行残缺的工具调用。
            # 与 esc_interrupted 路径一致，丢弃不完整的工具调用。
            ctx.usage.pop("_parse_failed_ids", None)
            return reasoning, content, ctx.usage, []

        # ★ 终态失败 / 截断（Responses）：输出不完整，工具参数可能在半截处
        #   被截断——``json_repair`` 可能把它修成合法参数，若继续下发将执行
        #   残缺工具（write / rm / bash 等有不可逆副作用）。与中断路径同一
        #   口径：丢弃不完整工具调用并给出明确提示；不再当作空响应重试。
        if ctx.stream_failed or ctx.stream_incomplete:
            if ctx.stream_failed:
                detail = ctx.stream_failure_message or "服务端返回失败"
                if not content:
                    content = f"(响应失败：{detail})"
                elif "响应失败" not in content:
                    content += " (响应失败)"
            else:
                reason = describe_incomplete_reason(ctx.stream_incomplete_reason)
                if not content:
                    content = f"(响应被截断：{reason})"
                elif "响应被截断" not in content:
                    content += f" (响应被截断：{reason})"
            ctx.usage.pop("_parse_failed_ids", None)
            if not ctx.silent:
                self._print_usage_summary(ctx)
            return reasoning, content, ctx.usage, []

        tool_calls, failed_ids = convert_tool_calls_map_with_status(ctx.tool_calls_map)
        # 工具调用参数同样可能夹带孤立代理项 → 递归清洗（进入消息列表/请求体
        # 前必须可 UTF-8 编码）。
        tool_calls = sanitize_surrogates_deep(tool_calls)
        if failed_ids:
            ctx.usage["_parse_failed_ids"] = failed_ids
        if not ctx.silent:
            self._print_usage_summary(ctx)

        if not content and not reasoning and not ctx.tool_calls_map:
            content = "(无内容)"

        return reasoning, content, ctx.usage, tool_calls

    async def _cleanup_display(self, ctx: StreamContext) -> None:
        """清理显示（全异步）。"""
        # ★ 幂等保护：已被调用过则跳过，防止 process() finally 与
        #   stream_call_async except CancelledError 重复调用
        if ctx._cleaned_up:
            return
        ctx._cleaned_up = True

        # ── 第 1 步：刷出剩余的 EventBus 缓冲事件 ───────────
        # flush 顺序：reasoning 尾事件先于 content 尾事件（推理→内容过渡顺序），
        # 且均先于后续 PhaseDoneEvent 发布——命令队列优先级（REASONING/CONTENT
        # 与 PhaseDone 同级 0）+ seq 保序保证渲染线程先渲染内容命令再渲染完成命令。
        self._reasoning_handler.flush(ctx.label)
        # ★ 修复（2026-10）：悬挂的孤立高代理项（低代理项始终未到达，如上游
        #   截断）以 U+FFFD 收尾——必须与对应通道的缓冲文本同序、且早于
        #   PhaseDoneEvent 发布，否则渲染侧永远收不到这段残留。走 handler 的
        #   buffer/flush 而不是直接 publish_event：插件替换/禁用该通道时同样
        #   生效（空处理器会静默丢弃）。
        pending_reasoning = ctx.flush_display_surrogate("reasoning")
        if pending_reasoning:
            self._reasoning_handler.buffer(pending_reasoning, ctx.label)
            self._reasoning_handler.flush(ctx.label)
        self._content_handler.flush(ctx.label)
        pending_content = ctx.flush_display_surrogate("content")
        if pending_content:
            self._content_handler.buffer(pending_content, ctx.label)
            self._content_handler.flush(ctx.label)

        # ⏳ 单次 await asyncio.sleep(0) 仅为事件循环让出（保留 CancelledError
        # 保护）；事件顺序由队列优先级 + seq 保证——flush 为同步 publish
        # （DisplayEventBus 无批处理启用）→ 内容命令先于 PhaseDoneCmd 入队。
        # 后续所有 publish_event 调用不再额外 sleep(0)。
        # ★ 保护：CancelledError 不跳过后续清理，防止渲染器泄漏
        try:
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            # 有意吞掉：确保渲染器清理不跳过。后续清理代码均为同步操作，
            # 不会再次触发 CancelledError。
            _logger.debug("_cleanup_display: 被取消，继续执行同步清理")
        except BaseException:
            if _extract_cancelled(sys.exc_info()[1]):
                _logger.debug("_cleanup_display: 被取消 (in group)，继续执行同步清理")
            else:
                raise

        # ── 第 2b 步：发布 PhaseDoneEvent（即使 silent=True 也要发） ─
        # ★ 标记追踪：在 content.py 或 tool_calls.py 中已发布的阶段事件，此处不再重复发送
        #   PhaseDoneEvent("reasoning") 由 content.py 在首次 content 到达时发布，
        #   PhaseDoneEvent("content") 由 tool_calls.py 在首次工具调用时发布。
        #   统一经 ctx.publish_phase_done_once() 去重（每流同 phase 至多一次）。
        #   ★ 修正（2026-07-31）：不再误用 phase_thinking_sent 判断「是否已发
        #     PhaseDone("reasoning")」——phase_thinking_sent 由 reasoning.py 在
        #     首个推理 chunk 置位（语义为「thinking 阶段已宣布」），与 PhaseDone
        #     发布无关；reasoning-only 流（有推理、无 content、无工具）此前因此
        #     从不发布 PhaseDone("reasoning")，导致 close_reasoning() 不执行、
        #     推理尾部无换行 token 滞留 parser 缓冲永不渲染。改为「始终尝试 +
        #     去重助手」：content.py 已发布时幂等跳过，reasoning-only 流在收尾
        #     必发布一次。
        if ctx.reasoning_full:
            ctx.publish_phase_done_once("reasoning")
        if ctx.content_full and not ctx.esc_interrupted:
            # ★ 2026-08-16 修复（多轮工具循环「最后一行不显示」）：
            #   不再要求 ``not ctx.tool_calls_map``——工具调用时 content 可能
            #   为空（推理后直接工具调用，tool_calls.py 未发布 content done），
            #   该条件会阻止流结束时发布 → 工具调用后的内容（内容B）无法关闭
            #   渲染通道，尾部无换行 token 滞留 parser 缓冲永不渲染。去掉后
            #   统一「始终尝试 + 去重助手」：已发布过（tool_calls.py）幂等跳过，
            #   未发布过（工具后内容）必发布一次。``not ctx.esc_interrupted``
            #   必须保留（中断文本 ContentChunk 晚于 PhaseDone 到达被丢弃）。
            ctx.publish_phase_done_once("content")

        # 🔥 中断标记：向前端发送 (已中断) 标记
        if ctx.esc_interrupted:
            if ctx.content_full:
                publish_event("ContentChunkEvent", text=f" ({_INTERRUPTED_MSG_TEXT})",
                              label=ctx.label or "")
            else:
                publish_event("ContentChunkEvent", text=_INTERRUPTED_MSG_TEXT,
                              label=ctx.label or "")
            # 🔥 发布 PhaseDoneEvent("content")（去重助手：每流恰一次）
            ctx.publish_phase_done_once("content")

        # 🔥 思考和回答完成 → segment_end 收尾信号。
        #    前端（主 Agent 消息区）据此收尾流式 markdown：渲染出所有剩余
        #    内容（close 渲染器刷出解析器残差）+ 清空流式指示（spinner 随块
        #    closed 回退静态）。
        #    - content 气泡已在第 2b 步闭合（content_full 时发布 content
        #      PhaseDone），故此处只需在内容命令之后发送收尾信号；
        #    - 无工具调用的纯思考/回答（含仅思考/仅回答）同样发送——不再只在
        #      工具调用分支发送，保证「思考和回答完成」在所有正常收尾路径都有
        #      事件；
        #    - 中断（esc_interrupted）不发送：不完整内容不应触发完成信号；
        #    - 工具参数接收中断（tracker.interrupted）同样不发送：不完整参数
        #      不应触发生成信号；
        #    - 终态失败 / 截断（Responses）同样不发送：输出不完整。
        if (
            not ctx.esc_interrupted
            and not ctx.tracker.interrupted
            and not ctx.stream_failed
            and not ctx.stream_incomplete
            and (ctx.content_full or ctx.reasoning_full or ctx.tool_calls_map)
        ):
            publish_event("PhaseDoneEvent", label=ctx.label or "", phase="segment_end")

        # ⏳ 再次保护：tracker.finalize() 需 await 取消内部 update Task
        # （该 Task 处于 ``asyncio.sleep(REFRESH_INTERVAL)`` 等待中，取消后
        # 需 await 回收），如果被取消跳过，tracker 的 _update_loop_async
        # Task 泄漏。
        try:
            await ctx.tracker.finalize()
        except asyncio.CancelledError:
            _logger.warning("_cleanup_display: tracker.finalize 被取消，强制清理")
            # 兜底强制取消 tracker task
            if ctx.tracker._task is not None:
                ctx.tracker._task.cancel()
            ctx.tracker._task = None
        except BaseException:
            if _extract_cancelled(sys.exc_info()[1]):
                _logger.warning("_cleanup_display: tracker.finalize 被取消 (in group)，强制清理")
                if ctx.tracker._task is not None:
                    ctx.tracker._task.cancel()
                ctx.tracker._task = None
            else:
                raise

        if not ctx.silent and (ctx.content_full or ctx.reasoning_full):
            text = "\r\033[K" if ctx.tracker.started else ""
            publish_output(text, level="raw")

        # ★ 流式增量清零（2026-08-19「上下文百分比要实时刷新」）：流式结束
        #   时把全局流式增量归零——随后上层把 assistant 消息追加进 messages
        #   并经 refresh_usage() 按消息全文重算真实百分比。若不清零，消息
        #   内容与流式增量会双计（百分比虚高）。本方法幂等（_cleaned_up
        #   保护），process() finally 与 stream_call_async 补调均只执行一次。
        try:
            from ._usage_hook import notify_streaming_usage
            notify_streaming_usage(0, ctx.label)
        except Exception:
            _logger.debug("流式结束清零上下文使用率失败", exc_info=True)

    def _print_usage_summary(self, ctx: StreamContext) -> None:
        """打印使用量摘要。"""
        if ctx.usage["input"] <= 0 and ctx.usage["output"] <= 0:
            return
        elapsed = time.perf_counter() - ctx.stream_start_time
        speed = ctx.usage["output"] / elapsed if elapsed > 0 and ctx.usage["output"] > 0 else 0.0
        ctx.usage["speed"] = speed
        set_stream_speed(speed)

        if ctx.display and ctx.label:
            ctx.display.update_speed(ctx.label, speed)


# ── async 流式调用入口 ─────────────────────────────────────

def _responses_parsed_to_chunk(parsed: dict) -> dict:
    """把 Responses 事件解析结果包装为 ``AsyncStreamPipeline`` 期望的 chunk。

    ``parse_responses_stream_chunk`` 返回的是统一增量结构
    ``{"content", "reasoning_content", "tool_calls", "usage"}``；而
    ``AsyncStreamPipeline.process`` 只消费 Chat Completions 形状
    ``{"choices": [{"delta": {...}}], "usage": ...}``。缺少本包装会导致
    Responses 的思考 / 回答 / 工具调用增量全部被 ``process`` 的
    ``choices`` 判空跳过（表现为「切换到 Responses 后没有任何输出」）。

    无增量的控制事件（如 ``response.output_item.added`` 的 message item）
    返回 ``{"choices": []}``——``process`` 会跳过内容处理，但 usage 仍会被
    ``_handle_usage`` 消费。

    终态回退字段（``final_content`` / ``final_reasoning`` /
    ``final_tool_calls``）原样挂在 chunk 顶层，供 ``process`` 补差 / 替换。
    """
    delta: dict = {}
    if parsed.get("reasoning_content"):
        delta["reasoning_content"] = parsed["reasoning_content"]
    if parsed.get("content"):
        delta["content"] = parsed["content"]
    if parsed.get("refusal"):
        delta["refusal"] = parsed["refusal"]
    if parsed.get("tool_calls"):
        delta["tool_calls"] = _normalize_unified_tool_calls(parsed["tool_calls"])
    chunk: dict = {"choices": [{"delta": delta}] if delta else []}
    if parsed.get("usage"):
        chunk["usage"] = parsed["usage"]
    for key in ("final_content", "final_reasoning", "final_tool_calls"):
        value = parsed.get(key)
        if value:
            chunk[key] = value
    status = parsed.get("stream_status")
    if status:
        chunk["stream_status"] = status
        if parsed.get("incomplete_reason") is not None:
            chunk["incomplete_reason"] = parsed.get("incomplete_reason")
    return chunk


#: 统一增量结构（Anthropic / Responses 适配器 parse_stream_chunk 产物）字段。
_UNIFIED_DELTA_KEYS = ("content", "reasoning_content", "tool_calls")


def _normalize_unified_tool_calls(tool_calls) -> list:
    """统一工具调用条目 → 管线 ``ToolCallsHandler`` 期望的 OpenAI delta 形状。

    Anthropic ``parse_stream_chunk`` 产出的工具条目是
    ``{"index", "id", "name", "arguments": dict}``，而流式工具处理器按
    ``tc["function"]["name"] / ["arguments"]`` 读取并累积参数——此前直接把
    原结构当 delta 传入，导致工具名 / 参数全部丢失（Anthropic 流式工具调用
    失效）。此处统一补齐 ``index`` / ``type`` / ``function``（字典参数序列化
    为 JSON 字符串），已符合 OpenAI delta 形状的条目原样透传。
    """
    normalized: list = []
    for fallback_index, tc in enumerate(tool_calls or []):
        if not isinstance(tc, dict):
            continue
        if isinstance(tc.get("function"), dict):
            normalized.append(tc)
            continue
        args = tc.get("arguments", "")
        if not isinstance(args, str):
            try:
                args = json.dumps(args if args is not None else {}, ensure_ascii=False)
            except (TypeError, ValueError):
                args = "{}"
        item: dict = {
            "index": tc.get("index", fallback_index),
            "type": "function",
            "function": {
                "name": str(tc.get("name") or ""),
                "arguments": args,
            },
        }
        if tc.get("id"):
            item["id"] = str(tc.get("id"))
        normalized.append(item)
    return normalized


def _same_tool_arguments(left: str, right: str) -> bool:
    """两段工具参数是否语义相同（JSON 等价，忽略空白 / 换行差异）。

    用于删除「delta 先于 output_item.added」时聚合在 ``-1`` 的残留条目：
    字符串直接比较会被 ``json.dumps`` 的空格差异误判，导致同一工具被执行两次。
    解析失败（半截 JSON）一律视为不同——保留残留，交由解析失败重试处理。
    """
    try:
        return json.loads(left) == json.loads(right)
    except (json.JSONDecodeError, TypeError, ValueError):
        return False


def _normalize_stream_chunk(chunk: dict) -> dict:
    """把统一增量结构归一化为 ``AsyncStreamPipeline`` 的 chunk 形状。

    内置适配器存在两种流式解析产物：

    - OpenAI 兼容：``{"choices": [{"delta": {...}}], "usage": ...}``（原生）；
    - Anthropic / Responses：``{"content", "reasoning_content",
      "tool_calls", "usage"}``（适配器统一结构）。

    ``process`` 只消费前者。此前 Anthropic / Responses 转换层直接产出统一
    结构，被 ``choices`` 判空静默跳过（思考 / 回答 / 工具调用全部丢失，表现
    为「无输出」）。在 ``process`` 入口统一归一化——一处修复覆盖全部 provider
    与未来适配器（根因在管线契约，不要求每个调用方各自包装）。
    """
    if not isinstance(chunk, dict):
        return {"choices": []}
    if chunk.get("choices") is not None:
        return chunk
    if any(key in chunk for key in _UNIFIED_DELTA_KEYS):
        return _responses_parsed_to_chunk(chunk)
    return chunk


async def stream_call_async(
    messages: list,
    model: str,
    is_reasoner: bool,
    tools: list | None = None,
    display=None,
    label: str | None = None,
    silent: bool = False,
    max_tokens: int | None = None,
) -> tuple:
    """异步流式调用模型并实时渲染输出。

    与同步 stream_call 接口对等。

    Args:
        is_reasoner: 是否推理模型
        silent: 静默模式，跳过所有终端输出
        max_tokens: 单次响应的最大输出 token 数（``None`` = 不主动设置，
            ``<=0`` = 不限制）

    返回 (reasoning_content, content, usage, tool_calls)。
    """
    from ...config import MODEL as default_model
    model = model or default_model

    # 通过适配器构建请求参数（含 thinking 参数注入等适配逻辑）
    from ..adapters.base import effective_api_type
    # API 类型按**模型对应档案**选择（无匹配档案回退当前生效档案）：
    # - responses  → /responses 端点与 input/instructions 结构；
    # - anthropic  → 强制 Anthropic Messages 协议；
    # - 其余（默认）→ 按模型名路由适配器（有模型档案时以档案 api_type 为准）。
    try:
        api_type = effective_api_type(model)
    except TypeError:
        api_type = effective_api_type()
    if api_type == "anthropic":
        from ..adapters.anthropic import AnthropicAdapter
        adapter = AnthropicAdapter()
    else:
        from .._adapter_manager import get_adapter
        adapter = get_adapter(model)
        try:
            from ...config.model_profiles import model_profile_for_model
            has_profile = model_profile_for_model(model) is not None
        except Exception:
            has_profile = False
        if has_profile and getattr(adapter, "_protocol", "") == "anthropic":
            from ..adapters.openai_compat import OpenAICompatAdapter
            adapter = OpenAICompatAdapter()
    if api_type == "responses":
        kwargs = adapter.build_responses_request_kwargs(
            messages=messages,
            model=model,
            tools=tools,
            stream=True,
            max_tokens=max_tokens,
        )
    else:
        kwargs = adapter.build_request_kwargs(
            messages=messages,
            model=model,
            tools=tools,
            stream=True,
            stream_options={"include_usage": True},
            max_tokens=max_tokens,
        )

    ctx = StreamContext(model, display, label, silent)
    # 「一切皆插件」：流式管线本身可经内核 ``ctx.stream`` 服务替换
    # （``create_pipeline()``）；内核缺失时回退内置 AsyncStreamPipeline。
    pipeline = None
    try:
        from ...core.adapters import kernel_runtime as _kr

        service = _kr.get_service("stream")
        if service is not None:
            pipeline = service.create_pipeline()
    except Exception:
        pipeline = None
    if pipeline is None:
        pipeline = AsyncStreamPipeline()

    # 流式开始时估算输入 token
    # 注（review 口径说明）：仅统计 content 字段，不含 tool_calls 参数——
    # 与上下文使用率统计（message_to_text 含工具调用参数）口径不同，live
    # input 显示为下限估算（可接受：live 展示为估计值，真实 usage 到达后
    # 由 _handle_usage 以精确值覆盖）。
    if display and label:
        # content 可能为 list（多模态 content blocks）——estimate_tokens 前转 str
        def _content_text(m):
            content = m.get("content", "") or ""
            if isinstance(content, list):
                try:
                    from ...core.context_selector import message_to_text
                    return message_to_text(m)
                except Exception:
                    return ""
            return content
        input_est = sum(estimate_tokens(_content_text(m)) for m in messages)
        display.update_live_input(label, input_est)

    try:
        _notify_stream_started()
        if api_type == "responses":
            # Responses API：SSE 事件（response.*）→ 统一增量格式，使
            # AsyncStreamPipeline.process() 按 choices[0].delta 路径解析。
            # 每流独立 state（适配器实例按模型缓存共享，必须隔离工具累积）。
            raw_iter = await chat_completions_async_responses(
                _copy_messages=False, **kwargs,
            )

            async def _responses_to_unified(raw):
                state: dict = {}
                try:
                    async for chunk in raw:
                        etype = chunk.get("type") if isinstance(chunk, dict) else ""
                        if etype == "response.incomplete":
                            ctx.stream_incomplete = True
                            details = (
                                chunk.get("response", {}).get("incomplete_details")
                                if isinstance(chunk.get("response"), dict) else None
                            )
                            if isinstance(details, dict):
                                ctx.stream_incomplete_reason = str(
                                    details.get("reason") or ""
                                )
                        elif etype in ("response.failed", "error"):
                            ctx.stream_failed = True
                            if not ctx.stream_failure_message:
                                payload = chunk.get("response") if etype == "response.failed" else chunk
                                payload = payload if isinstance(payload, dict) else {}
                                error = payload.get("error") if isinstance(payload.get("error"), dict) else payload
                                ctx.stream_failure_message = str(
                                    error.get("message") or error.get("code")
                                    or error.get("type") or etype
                                )
                        parsed = adapter.parse_responses_stream_chunk(chunk, state)
                        yield _responses_parsed_to_chunk(parsed)
                        # response.completed / incomplete 是流的终止事件：部分兼容
                        # 网关在发出后不关闭 SSE 连接，主动结束避免空闲超时挂起。
                        if etype in ("response.completed", "response.incomplete"):
                            return
                except asyncio.CancelledError:
                    raise
                except GeneratorExit:
                    raise
                except BaseException:
                    # 失败 / 连接错误：标记本流失败——上层 ``_build_result`` 据此
                    # 丢弃不完整工具调用并给出明确提示（已产出部分内容不再重试）。
                    ctx.stream_failed = True
                    if not ctx.stream_failure_message:
                        ctx.stream_failure_message = str(state.get("failure_message") or "")
                    raise
                finally:
                    aclose = getattr(raw, "aclose", None)
                    if callable(aclose):
                        try:
                            await aclose()
                        except Exception:
                            _logger.debug("关闭 Responses 原始流异常", exc_info=True)
            response_iter = _responses_to_unified(raw_iter)
        elif api_type == "anthropic" or getattr(adapter, '_protocol', '') == 'anthropic':
            # base_url 不传 adapter._base_url（那是适配器构造默认值，不随
            # /models 档案变化）——交由客户端按 model 解析接口地址并在端点
            # 规范化后请求 .../messages。
            raw_iter = await chat_completions_async_anthropic(
                _copy_messages=False, **kwargs,
            )
            # ★ 转换层：将 Anthropic SSE chunks 转换为统一格式（OpenAI 兼容），
            #    使 AsyncStreamPipeline.process() 能按 choices[0].delta.content 路径解析。
            # ★ 并发安全：为每条流创建独立的工具累积状态 dict——适配器实例被
            #    _adapter_manager 按模型缓存共享，实例级 _stream_tool_acc 会被
            #    并发流交叉污染（工具参数串流），故显式传入每流独立 state。
            async def _anthropic_to_unified(raw):
                tool_acc: dict = {}
                try:
                    async for chunk in raw:
                        yield adapter.parse_stream_chunk(chunk, tool_acc)
                finally:
                    aclose = getattr(raw, "aclose", None)
                    if callable(aclose):
                        try:
                            await aclose()
                        except Exception:
                            _logger.debug("关闭 Anthropic 原始流异常", exc_info=True)
            response_iter = _anthropic_to_unified(raw_iter)
        else:
            response_iter = await chat_completions_async(
                _copy_messages=False, **kwargs,
            )
        # response_iter 是 AsyncIterator[dict]（统一格式）
        result = await pipeline.process(ctx, response_iter, silent)
        # ★ 空响应（无正文/无推理/无工具调用）不是合法回答：抛 EmptyResponseError
        #   交由重试层原样重发（此时尚未产出任何内容，重启流幂等安全），而不是
        #   落占位文本「(无内容)」让本轮无声结束（用户被迫手动「继续」）。
        _raise_if_empty_stream(ctx)
        return result
    except asyncio.CancelledError:
        # ★ 区分用户中断与外部取消（2026-12-07 修复 ``-p`` 退出挂死）：
        #   用户中断（ESC/Ctrl+C）沿用原语义——返回已累积内容（中断是正常
        #   流程，不是错误）；外部取消（进程退出 / 消息队列消费者任务被
        #   cancel）必须向上传播，否则取消被吞掉后消费循环照常继续，退出时
        #   ``await consume_task`` 永久阻塞。
        if not await is_interrupted_async():
            _logger.debug("stream_call_async 被外部取消，清理后向上传播")
            if not ctx._cleaned_up:
                try:
                    await pipeline._cleanup_display(ctx)
                except BaseException:
                    _logger.debug("外部取消路径清理异常（忽略）", exc_info=True)
            raise
        # DEBUG 级别而非 WARNING：取消是正常流程（中断关闭），非错误事件
        _logger.debug("stream_call_async 被用户中断，返回已累积内容")
        result = pipeline._build_result(ctx)
        # ★ 补调 _cleanup_display：process() 的 finally 块在 CancelledError
        # 直接抛到 stream_call_async 时不会执行，导致渲染器泄漏、
        # PhaseDoneEvent 不发布、tracker task 泄漏。
        # 但仅当 process() 尚未执行 _cleanup_display 时才补调。
        # 通过在 _cleanup_display() 中添加幂等保护，只在此处未被
        # process() finally 调用过时才补调。
        if not ctx._cleaned_up:
            try:
                await pipeline._cleanup_display(ctx)
            except asyncio.CancelledError:
                pass
            except BaseException:
                if _extract_cancelled(sys.exc_info()[1]):
                    pass
                else:
                    raise
        return result
    except KeyboardInterrupt:
        raise
    except BaseException as e:
        # Python 3.11+: BaseExceptionGroup 包装的 CancelledError（例如
        # 清理期间 aclose() 被取消）不会匹配 except CancelledError。
        if _extract_cancelled(e):
            if not await is_interrupted_async():
                _logger.debug("stream_call_async 被外部取消 (in group)，向上传播")
                raise
            _logger.debug("stream_call_async 被用户中断 (in group)，返回已累积内容")
        elif not ctx.content_full and not ctx.reasoning_full and not ctx.tool_calls_map:
            # ★ 尚未产出任何内容（空响应 / 首个 SSE 块前就失败/超时）：重新抛出，
            # 交由 retry_api_call_async 重试（默认最多 10 次）。此时重启流
            # 不会重复渲染任何内容，幂等安全。process() 的 finally 已执行
            # _cleanup_display，无需重复清理。
            _logger.warning("stream_call_async 流式异常（未产出内容）：%s，交由重试层重试", e)
            raise
        else:
            # ★ 已产出部分内容：不重试（重启流会重复渲染已显示内容）。但必须
            # 标记为失败：_build_result 会追加「响应失败」提示并丢弃可能残缺
            # 的 tool_calls（此前静默把半截回答当完整结果保存）。
            _logger.warning("stream_call_async 流式异常（已产出部分内容）：%s，返回已累积内容", e)
            if not ctx.esc_interrupted and not ctx.tracker.interrupted:
                ctx.stream_failed = True
                if not ctx.stream_failure_message:
                    ctx.stream_failure_message = str(e) or "流式响应中断"
        result = pipeline._build_result(ctx)
        if not ctx._cleaned_up:
            try:
                await pipeline._cleanup_display(ctx)
            except asyncio.CancelledError:
                pass
            except BaseException:
                if _extract_cancelled(sys.exc_info()[1]):
                    pass
                else:
                    raise
        return result
    finally:
        _notify_stream_ended()


__all__ = [
    "stream_call_async", "AsyncStreamPipeline", "StreamIdleTimeoutError",
    "is_empty_stream_result",
]
