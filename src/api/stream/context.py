"""StreamContext — 流式处理的共享状态容器"""
from __future__ import annotations
import time

from ..events import publish_event
from ..stream_parse import ToolParseTracker
from ..stats import add_token_size, adjust_token_size
from ...core.tokens import count_cjk_other, estimate_tokens_from_counts
from ..._unicode_text import (
    REPLACEMENT_CHARACTER,
    has_surrogate,
    sanitize_surrogates,
    split_trailing_high_surrogate,
)


class StreamContext:
    """流式处理的共享状态

    各 handler 通过此对象共享和更新状态。
    """

    def __init__(self, model: str, display, label: str, silent: bool):
        self.model = model
        self.display = display
        self.label = label
        self.silent = silent

        # 模型阶段
        self.is_reasoning = True
        self.phase_thinking_sent = False
        self.phase_answering_sent = False

        # 内容累积
        self.content_full: str = ""
        self.reasoning_full: str = ""
        #: 流式**渲染增量**的悬挂高代理项（channel → 悬挂字符）。
        #:   UTF-16 代理对被拆到两个 delta 帧时（帧内 JSON 各自转义一个代理
        #:   项），先挂起高代理项、与下一增量拼接后再渲染，避免被拆开的
        #:   emoji 渲染成两个 U+FFFD（见 ``prepare_display_delta``）。
        #:   仅影响渲染：``content_full`` / ``reasoning_full`` 累积原文，
        #:   结果构建时统一清洗（相邻代理对还原为完整码点）。
        self._pending_high_surrogates: dict[str, str] = {}
        #: 上下文占用口径的流式增量：**content + 工具调用参数**的整体估算
        #:   （``estimate_tokens_from_counts``，与消息追加后
        #:   ``MessageStatsCache`` 口径一致——``message_to_text`` 完整纳入
        #:   content 与 tool_calls 参数）。供 ``update_streaming_usage`` 实时
        #:   刷新模式行 ``main · N%``——reasoning 不随请求回传不计入；
        #:   工具参数随历史回传必须计入（否则模型流式生成工具调用参数时
        #:   百分比不动、结束后又跳变）。
        self.streamed_output_tokens: int = 0

        # 使用量
        self.usage = {"input": 0, "output": 0, "input_cache_hit": 0, "input_cache_miss": 0}
        self.usage_accumulated = False

        # 工具调用
        self.tool_calls_map: dict = {}
        self.tracker = ToolParseTracker(self.tool_calls_map, display, label, silent=silent)

        # 中断
        self.esc_interrupted = False
        # ★ Bug B 修复：流迭代器因 Task 被取消而非正常结束
        self.task_cancelled = False

        # ── Responses 终态（response.failed / response.incomplete）──
        # 两者都意味着「本轮输出不完整」：工具参数可能在半截处被截断/失败，
        # 绝不能进入工具执行（半成品 JSON 可能被 json_repair 修成合法参数，
        # 造成误执行 / 不可逆副作用）。``_build_result`` 据此丢弃 tool_calls
        # 并给出明确提示；``is_empty_stream_result`` 不再当作空响应重试。
        #: 流在 ``response.failed`` / 流内 ``error`` 事件后异常结束
        self.stream_failed = False
        #: 失败原因（服务端 message，用于结果提示）
        self.stream_failure_message = ""
        #: 流以 ``response.incomplete`` 结束（max_output_tokens / content_filter）
        self.stream_incomplete = False
        #: 未完成原因（``incomplete_details.reason`` 原始值）
        self.stream_incomplete_reason = ""

        # 计时
        self.stream_start_time = time.perf_counter()
        self._now: float = 0.0

        # 速度追踪
        self.speed_chunk_count = 0
        self.speed_last_update = self.stream_start_time
        self.speed_update_interval = 0.5
        self.last_live_est = 0
        self.token_estimate: int = 0
        self._live_total_dirty = False

        # ── 估算口径状态（字符分类增量 → 整体估算）────────────────────────
        # 逐 delta 分别调用 estimate_tokens 再求和会因 ``max(1, ...)`` 下限
        # 系统性高估（英文小分片可达 3 倍以上）。此处改为对每个增量只做
        # 字符分类计数累加，再用 estimate_tokens_from_counts 还原「累计全文
        # 整体估算」——数值与直接对全文调用 estimate_tokens 完全一致，且
        # 每 delta 仅 O(len(delta))。
        self._reasoning_cjk = 0
        self._reasoning_other = 0
        self._content_cjk = 0
        self._content_other = 0
        self._args_cjk = 0
        self._args_other = 0
        # 本流已通过 add_token_size 累加的估算总量——真实 usage 到达时用
        # ``真实 output - 本值`` 修正全局总 tok（状态栏）与速度分子。
        self.stream_added_tokens: int = 0

        # 状态标记（显式初始化，消除 getattr 防御式访问）
        self.final_usage_received = False
        self._cleaned_up = False

        # PhaseDone 发布去重标志（content.py / tool_calls.py / pipeline_async.py 共用）
        # 同 phase 每流至多发布一次；由 publish_phase_done_once() 读取并置位。
        self.phase_done_reasoning_sent = False
        self.phase_done_content_sent = False

    @property
    def now(self) -> float:
        """当前时间戳缓存（被 SpeedHandler 等高频调用时避免系统调用开销）。"""
        now = self._now
        return now if now > 0 else time.perf_counter()

    def publish_phase_done_once(self, phase: str) -> bool:
        """发布 PhaseDone 事件（同 phase 每流至多一次）。

        供 content.py / tool_calls.py / pipeline_async.py 统一调用，
        消除分散的「发布 + 置位」样板（原注释预告的 _phase_done_*_sent
        去重标记统一收敛于此）。

        Args:
            phase: 阶段名。"reasoning"/"content" 走去重（首次发布返回 True，
                二次返回 False，幂等跳过）；其他 phase（如 "segment_end"）
                直接发布且不置位，保留既有每次发布语义。

        Returns:
            True 表示本次已发布；False 表示该 phase 已发布过（幂等跳过）。
        """
        if phase == "reasoning":
            if self.phase_done_reasoning_sent:
                return False
            self.phase_done_reasoning_sent = True
        elif phase == "content":
            if self.phase_done_content_sent:
                return False
            self.phase_done_content_sent = True
        publish_event("PhaseDoneEvent", label=self.label or "", phase=phase)
        return True

    # ═══════════════════════════════════════════════════════════
    # 输出估算（字符分类增量 → 整体估算，单一口径）
    # ═══════════════════════════════════════════════════════════

    def _sync_estimate(self) -> int:
        """重算本流输出估算，返回 ``token_estimate`` 增量（>=0）。

        - ``token_estimate``：reasoning + content + 工具参数的整体估算总量
          （供 SpeedHandler 的会话 output 估算与全局总 tok）；
        - ``streamed_output_tokens``：**content + 工具调用参数**的整体估算
          ——上下文占用口径（reasoning 不随请求回传不计入；工具参数随
          历史请求回传须计入），与消息追加后 ``MessageStatsCache``
          （``message_to_text`` 完整纳入 content 与参数）一致，避免流式
          结束后百分比回落跳变；
        - 增量 >0 时同步 ``add_token_size`` 并累计 ``stream_added_tokens``
          （供真实 usage 修正）。
        """
        old = self.token_estimate
        total = (
            estimate_tokens_from_counts(self._reasoning_cjk, self._reasoning_other)
            + estimate_tokens_from_counts(self._content_cjk, self._content_other)
            + estimate_tokens_from_counts(self._args_cjk, self._args_other)
        )
        self.token_estimate = total
        # 上下文增量 = content + 工具参数（不含 reasoning）。
        self.streamed_output_tokens = estimate_tokens_from_counts(
            self._content_cjk + self._args_cjk,
            self._content_other + self._args_other,
        )
        delta = total - old
        if delta > 0:
            add_token_size(delta)
            self.stream_added_tokens += delta
        return delta

    def add_reasoning_delta(self, text: str) -> int:
        """累积 reasoning 增量并重算估算（返回 token_estimate 增量）。"""
        if not text:
            return 0
        cjk, other = count_cjk_other(text)
        self._reasoning_cjk += cjk
        self._reasoning_other += other
        return self._sync_estimate()

    def add_content_delta(self, text: str) -> int:
        """累积 content 增量并重算估算（返回 token_estimate 增量）。"""
        if not text:
            return 0
        cjk, other = count_cjk_other(text)
        self._content_cjk += cjk
        self._content_other += other
        return self._sync_estimate()

    def add_args_delta(self, text: str) -> int:
        """累积工具参数增量并重算估算（返回 token_estimate 增量）。"""
        if not text:
            return 0
        cjk, other = count_cjk_other(text)
        self._args_cjk += cjk
        self._args_other += other
        return self._sync_estimate()

    # ═══════════════════════════════════════════════════════════
    # 流式增量代理项清洗（无法以 UTF-8 编码的孤立代理项）
    # ═══════════════════════════════════════════════════════════

    def prepare_display_delta(self, text: str, channel: str = "content") -> str:
        """把流式增量转换为可安全渲染 / 编码的文本。

        模型服务端可能把 emoji 的 UTF-16 代理对拆到两个 SSE 帧（两帧 JSON 里
        各自是 ``\\ud83d`` / ``\\ude00`` 转义），解析后每帧都是**孤立代理项**
        ——它无法以 UTF-8 编码（渲染写终端 / 会话保存都会抛
        ``UnicodeEncodeError: surrogates not allowed``）。

        处理规则（与 ``_unicode_text.sanitize_surrogates`` 同一口径）：
          - 与上一增量挂起的**高代理项**拼接：跨帧代理对还原为完整 emoji；
          - 本增量末尾新出现的悬挂高代理项先挂起，等下一增量再判断；
          - 其余孤立代理项替换为 U+FFFD。

        Args:
            text: 本帧增量原文。
            channel: 增量通道（``"content"`` / ``"reasoning"``）。各通道独立
                挂起——跨通道拼接会把两个不相干的代理项错配成一个码点。

        Returns:
            可安全渲染的文本（无有效内容时返回空串）。
        """
        if not text:
            return ""
        pending = self._pending_high_surrogates.pop(channel, "")
        if pending:
            text = pending + text
        if not has_surrogate(text):
            return text
        text, pending = split_trailing_high_surrogate(text)
        if pending:
            self._pending_high_surrogates[channel] = pending
        return sanitize_surrogates(text) if text else ""

    def flush_display_surrogate(self, channel: str = "content") -> str:
        """流结束收尾：返回该通道仍未配对的悬挂高代理项（U+FFFD）。

        低代理项始终未到达时（上游截断），悬挂的高代理项不能留在渲染缓冲
        里，统一以 U+FFFD 收尾后由调用方发布最后一帧事件。
        """
        pending = self._pending_high_surrogates.pop(channel, "")
        return REPLACEMENT_CHARACTER if pending else ""

    def apply_real_usage(self, real_output: int) -> None:
        """真实 usage 到达：把本流估算累加修正为真实 output（可为负修正）。

        流式期间 ``add_token_size`` 累加估算值；此处以
        ``真实 output - stream_added_tokens`` 修正全局总 tok，使状态栏
        「总tok」与 /usage 的真实统计一致。
        """
        try:
            real = int(real_output or 0)
        except (TypeError, ValueError, OverflowError):
            real = 0
        correction = real - self.stream_added_tokens
        if correction:
            adjust_token_size(correction)
        self.stream_added_tokens = max(0, real)

    # ═══════════════════════════════════════════════════════════
    # 渲染器属性已移除（2026-10 架构清理）：渲染统一由 ChatUIConsumer 管理，
    # 原向后兼容占位属性 reasoning_renderer / content_renderer 无外部引用，
    # 已删除（避免死代码滞留）。
    # ═══════════════════════════════════════════════════════════
