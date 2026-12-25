"""InputBufferEditor — TUI 输入缓冲编辑 + 历史 + 队列（提取自 _input.py，方向A 步骤1）。

将 Input 上帝类中的缓冲状态、编辑方法、历史管理、队列与回显逻辑逐行迁移，
保持零逻辑改动：
  - 缓冲状态: _buffer / _cursor_pos / _queued（FIFO 排队）/ _input_ready / _lock
  - 编辑方法: handle_char / handle_chars / set_buffer / _backspace / _left / _right /
              _up / _down / _home / _end / _word_left / _word_right / _delete /
              _delete_word_left / _kill_to_bol / _kill_to_eol / _enter
  - 历史管理: load_history / _append_history / _history* / _unescape
  - 队列: get_queued_input / has_queued_input / drain_all / reset / get_current_text
  - 回显: _echo / _history_indicator

InputBufferEditor 通过构造注入 ``echo_callback``（缺省 None 时 _echo 静默）与
``history_io`` 历史文件 I/O 适配器（由 _input.py 注入，保持测试 patch 路径）。

历史写盘决策（方向A 步骤1 评估，2026-07-31）：
  ``_append_history`` 保持每 Enter 调用一次 ``_append_to_history_file``
  （**保持现状**）。批量化会引入崩溃时历史丢失风险与退出冲刷复杂度，收益低，
  故不批量化。

★ review 方向（2026-08-05）：线程模型收敛——每 Enter 创建 daemon 线程改为
  共享串行后台 writer（``_HistoryDiskWriter``：单 daemon 线程 + 有界队列）。
  「不批量化」决策不变（写入仍逐条异步落盘），仅复用线程、防高频 Enter 的
  线程创建开销与磁盘竞争（详见 _HistoryDiskWriter 注释）。

★ 模块边界（2026-08-05 架构优化）：历史写盘已拆分至 ``_history_disk.py``
  （``_safe_disk_append``/``_HistoryDiskWriter``/``_HISTORY_DISK_WRITER``）；
  本模块经 re-export 保持旧导入路径兼容（``from src.tui._input_buffer import
  _HISTORY_DISK_WRITER`` 等）。编辑/历史/队列主体（InputBufferEditor）保留。

设计模式: 策略（Strategy）——编辑算法族与 I/O 解耦。
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable

from src._ansi_text import sanitize_paste
from src._unicode_text import sanitize_surrogates
from src.api.escape_monitor.history import _HISTORY_MAX_ENTRIES

# ★ 历史写盘（模块边界优化，2026-08-05）：_safe_disk_append /
#   _HistoryDiskWriter / _HISTORY_DISK_WRITER 迁至 _history_disk.py（后台
#   写盘独立职责）；本模块 re-export 保持旧导入路径兼容
#   （``from src.tui._input_buffer import _HISTORY_DISK_WRITER`` 等）。
from src.tui._history_disk import (
    _safe_disk_append,
    _HistoryDiskWriter,
    _HISTORY_DISK_WRITER,
)

_logger = logging.getLogger(__name__)

#: 输入缓冲撤销栈上限（超出丢弃最旧撤销点）。
_UNDO_LIMIT = 200
#: 同类连续编辑合并窗口（秒）——窗口内的连续输入/删除合并为一个撤销单元，
#: 避免「每敲一个字符一个撤销点」。
_UNDO_COALESCE_SECONDS = 0.8

#: 粘贴文本控制字符过滤由 ``src._ansi_text.sanitize_paste`` 统一实现
#: （ANSI 整段剥离 + C0/C1/DEL 删除，保留多行 \n / 制表 \t）。


# ═══════════════════════════════════════════════════════════
# InputBufferEditor — 缓冲编辑 + 历史 + 队列
# ═══════════════════════════════════════════════════════════

class InputBufferEditor:
    """输入缓冲编辑 + 历史 + 队列。

    负责缓冲状态、编辑操作、历史管理与队列语义（_input_ready 事件），
    不含原始 I/O（InputIO 承担）与事件分发（InputDispatcher 承担）。

    ``echo_callback`` 缺省 None 时 ``_echo`` 静默（不输出）；
    ``history_io`` 提供历史文件读写适配（测试可注入 mock 隔离磁盘）。
    """

    def __init__(
        self,
        history_file: Path,
        echo_callback: Callable[[str, int], None] | None = None,
        history_io=None,
    ) -> None:
        # ── 缓冲状态（原 InputBuffer） ──
        self._buffer: str = ""
        self._cursor_pos: int = 0
        # ★ 2026-12（用户需求）：排队输入由单槽改为无上限 FIFO 队列——AI 流式
        #   输出期间可连续按 Enter 提交多条，全部保留、逐条处理（修复前第二次
        #   Enter 被 ``_enter`` 早退丢弃）。``_input_ready`` 事件与队列非空
        #   同步，供 ``wait_until_ready`` 等既有读取方使用。
        self._queued: deque[str] = deque()
        # ★ 2026-12（用户需求：Ctrl+Enter 生成中「插话」）：插话消息队列——
        #   生成中按 Ctrl+Enter 提交的文本（不打断当前生成），由 Pipeline
        #   在当前轮下一个模型调用前经 ``take_interjections`` 取出并注入本轮
        #   上下文；不走 ``_queued``（排队输入，等本轮结束才处理），不置位
        #   ``_input_ready``（插话不是 ``wait_for_user_input`` 的消费对象）。
        #   本轮结束仍未注入的由 ``_on_round_end`` 兜底转为排队输入（优先）。
        self._interjections: deque[str] = deque()
        self._input_ready = threading.Event()
        self._lock = threading.Lock()
        self._echo_callback = echo_callback
        #: 命令直连判定回调（``cb(text) -> bool``，由 app_loop 注入）。
        #: 返回 True 表示本次 Enter 提交的斜杠命令已由上层直接调度执行，
        #: 不进入排队输入（``_submitted_text`` / ``_input_ready``）。
        self._direct_submit_callback: Callable[[str], bool] | None = None

        # ── 历史（原 InputBuffer） ──
        self._history: list[str] = []
        self._history_idx: int = -1
        self._saved_input_before_history: str = ""
        # P2-1：魔法数字 1000 → 收敛至 _HISTORY_MAX_ENTRIES（escape_monitor._history 常量）
        # P3-2 说明：history_file 参数不参与 I/O——历史读写经构造注入的
        # ``_history_io`` 适配器（_input.py 注入 _HistoryIO）；history_file 仅
        # 保留作日志/兼容参数（旧 API 签名约束，load_history / _append_history_locked
        # 均不直接使用此路径）。
        self._history_file = history_file
        self._history_max_entries = _HISTORY_MAX_ENTRIES

        # ── 历史文件 I/O 适配器（由 _input.py 注入，保持测试 patch 路径） ──
        self._history_io = history_io

        # ── 反向历史搜索（方向D 步骤14，Ctrl+R 配置门控） ──
        self._search_query: str = ""
        self._search_matches: list[str] = []
        self._search_idx: int = -1
        self._search_active: bool = False
        self._search_saved_buffer: str = ""

        # ── 撤销 / 重做栈（2026-10-07 操作优化：Ctrl+Z / Ctrl+Y） ──
        # 元素为 ``(buffer, cursor_pos)`` 快照；连续同类编辑按
        # ``_UNDO_COALESCE_SECONDS`` 窗口合并为一个撤销单元。
        self._undo_stack: list = []
        self._redo_stack: list = []
        self._undo_coalesce_key = None
        self._undo_last_ts: float = 0.0

    # ═══════════════════════════════════════════════════════
    # 回调
    # ═══════════════════════════════════════════════════════

    def set_echo_callback(self, cb) -> None:
        """设置流式输入回显回调。

        cb 签名: (display_text: str, cursor_pos: int) -> None
        """
        self._echo_callback = cb

    def set_direct_submit_callback(self, cb) -> None:
        """设置命令直连判定回调（``cb(text) -> bool``）。

        返回 True 表示该斜杠命令已由上层直接调度执行——本次 Enter 只清空
        编辑缓冲并记录历史，**不**写入 ``_submitted_text`` / 不置位
        ``_input_ready``，因此命令不会进入消息队列。

        回调在 render 线程持 ``self._lock`` 调用，必须快速、非阻塞，且不得
        回调本编辑器的方法（否则自锁）。
        """
        self._direct_submit_callback = cb

    # ═══════════════════════════════════════════════════════
    # 撤销 / 重做（2026-10-07 操作优化：Ctrl+Z / Ctrl+Y）
    # ═══════════════════════════════════════════════════════

    def _push_undo(self, coalesce_key=None) -> None:
        """编辑前记录撤销点（调用方须持 ``self._lock``）。

        同类连续编辑（``coalesce_key`` 相同且间隔 < ``_UNDO_COALESCE_SECONDS``）
        合并为一个撤销单元——避免逐字符撤销点（输入一行文字撤销一次即整行
        消失）；``coalesce_key=None`` 表示每次独立撤销点（结构性编辑：kill /
        粘贴 / 历史导航等）。
        """
        now = time.monotonic()
        if (
            coalesce_key is not None
            and self._undo_coalesce_key == coalesce_key
            and now - self._undo_last_ts < _UNDO_COALESCE_SECONDS
        ):
            self._undo_last_ts = now
            return
        self._undo_stack.append((self._buffer, self._cursor_pos))
        if len(self._undo_stack) > _UNDO_LIMIT:
            del self._undo_stack[0]
        self._redo_stack.clear()
        self._undo_coalesce_key = coalesce_key
        self._undo_last_ts = now

    def _undo(self) -> None:
        """撤销最近一次编辑（Ctrl+Z）；无撤销点时 no-op。"""
        with self._lock:
            if not self._undo_stack:
                return
            self._redo_stack.append((self._buffer, self._cursor_pos))
            buf, pos = self._undo_stack.pop()
            self._buffer = buf
            self._cursor_pos = max(0, min(int(pos), len(buf)))
            self._undo_coalesce_key = None
            text = self._buffer
        self._echo(text)

    def _redo(self) -> None:
        """重做被撤销的编辑（Ctrl+Y）；无重做点时 no-op。"""
        with self._lock:
            if not self._redo_stack:
                return
            self._undo_stack.append((self._buffer, self._cursor_pos))
            buf, pos = self._redo_stack.pop()
            self._buffer = buf
            self._cursor_pos = max(0, min(int(pos), len(buf)))
            self._undo_coalesce_key = None
            text = self._buffer
        self._echo(text)

    def clear_undo(self) -> None:
        """清空撤销/重做栈（提交 / 重置 / 清空缓冲时调用）。"""
        with self._lock:
            self._undo_stack.clear()
            self._redo_stack.clear()
            self._undo_coalesce_key = None
            self._undo_last_ts = 0.0

    # ═══════════════════════════════════════════════════════
    # 缓冲操作（原 InputBuffer → 内联为实例方法）
    # ═══════════════════════════════════════════════════════

    def handle_char(self, ch: str) -> None:
        """处理流式输入字符：插入到缓冲区光标位置并回显。"""
        if not (ch.isprintable() or ch in (' ', '\t', '\n')):
            return
        with self._lock:
            self._push_undo(("char",))
            if self._history_idx >= 0:
                self._history_idx = -1
            self._buffer = (
                self._buffer[:self._cursor_pos]
                + ch
                + self._buffer[self._cursor_pos:]
            )
            # P2-3：按「有效字符数」步进（完整代理对计 1 个字符）——原
            # ``+= len(ch)`` 对代理对字符（如 emoji 在部分环境以两个 code
            # point 表示）步进 2，而 _left/_right/_backspace 按 code point
            # 移动 1 位，光标落在代理对中间再退格会切出孤立代理。
            self._cursor_pos += self._char_count(ch)
            text = self._buffer
        self._echo(text)

    @staticmethod
    def _char_count(ch: str) -> int:
        """有效字符数（code point 计数，完整代理对按 1 个字符计）。

        P2-3：handle_char 插入内容可能含 UTF-16 代理对（高代理 0xD800-
        0xDBFF + 低代理 0xDC00-0xDFFF 连续出现）——按 ``len(ch)`` 步进会把
        代理对计为 2 个位置，与 _left/_right/_backspace 的 code point 移动
        语义不一致。本 helper 将连续代理对计为 1 个字符，保证步进与删除
        语义统一（删除时见 _backspace/_delete 的代理对整体钳制）。
        """
        count = 0
        i = 0
        n = len(ch)
        while i < n:
            cp = ord(ch[i])
            if (
                0xD800 <= cp <= 0xDBFF
                and i + 1 < n
                and 0xDC00 <= ord(ch[i + 1]) <= 0xDFFF
            ):
                i += 2
            else:
                i += 1
            count += 1
        return count

    # ── 词边界 helper（2026-08-14 提取） ──
    # 原 _word_left / _word_right / _delete_word_left / _delete_word_right
    # 各含重复的 while 词字符扫描（isalnum / '_' 判定）——统一收敛为三个
    # helper，消除 4 处漂移（语义逐一核对，见各 helper 注释）。

    @staticmethod
    def _is_word_char(ch: str) -> bool:
        """词字符判定（readline 词边界语义：字母数字或下划线）。"""
        return ch.isalnum() or ch == '_'

    @staticmethod
    def _prev_word_start(text: str, pos: int) -> int:
        """光标 pos 前一个词的起始位置（word_left / delete_word_left 共用）。

        从 pos-1 向前：先跳过非词字符（分隔符），再跳过词字符；返回词起始
        位置。与原 _word_left / _delete_word_left 的 while 扫描逻辑逐行等价。
        """
        if pos <= 0:
            return 0
        p = pos - 1
        while p >= 0 and not InputBufferEditor._is_word_char(text[p]):
            p -= 1
        while p >= 0 and InputBufferEditor._is_word_char(text[p]):
            p -= 1
        return p + 1

    @staticmethod
    def _next_word_end(text: str, pos: int) -> int:
        """光标 pos 后下一个词的结束位置（delete_word_right 语义：停在词尾）。

        从 pos 向后：先跳过非词字符，再跳过词字符；返回词结束位置（不跳过
        词后的非词字符——与原 _delete_word_right 的 while 扫描逻辑逐行等价）。
        """
        n = len(text)
        if pos >= n:
            return n
        p = pos
        while p < n and not InputBufferEditor._is_word_char(text[p]):
            p += 1
        while p < n and InputBufferEditor._is_word_char(text[p]):
            p += 1
        return p

    @staticmethod
    def _next_word_start(text: str, pos: int) -> int:
        """光标 pos 后下一个词的起始位置（word_right 语义：跨过词后的分隔符）。

        复用 ``_next_word_end`` 定位词尾后继续跳过非词字符（分隔符），返回
        下一个词开头。与原 _word_right 的 while 扫描逻辑逐行等价。
        """
        n = len(text)
        p = InputBufferEditor._next_word_end(text, pos)
        while p < n and not InputBufferEditor._is_word_char(text[p]):
            p += 1
        return p

    def handle_chars(self, text: str) -> None:
        """批量处理多个字符（粘贴/预填场景），只在全部插入后触发一次回显。

        PERF-6：大粘贴用 list 拼接 ``''.join(parts)``（避免三次切片+拼接的
        多重临时分配，超大粘贴单次 O(n) 完成）。

        方向2（handle_chars \\r 过滤）：粘贴文本含 \\r（CR）不进入缓冲
        （``text.replace("\\r", "")``——\\n 保留用于多行输入）。仅影响粘贴/
        预填路径（``set_buffer`` 不受影响）。
        """
        text = sanitize_paste(text, multiline=True)
        with self._lock:
            self._push_undo(("paste",))
            if self._history_idx >= 0:
                self._history_idx = -1
            parts = [
                self._buffer[:self._cursor_pos],
                text,
                self._buffer[self._cursor_pos:],
            ]
            self._buffer = ''.join(parts)
            # P2-3 一致性（2026-08-14）：按「有效字符数」步进（与 handle_char
            # 的 _char_count 语义统一）——修复前 ``+= len(text)`` 对含 UTF-16
            # 代理对文本（粘贴/预填场景）步进 2 与 _left/_right/_backspace 的
            # code point 移动语义不一致，光标可能落在代理对中间。
            self._cursor_pos += self._char_count(text)
            result = self._buffer
        self._echo(result)

    @property
    def _submitted_text(self) -> str:
        """兼容访问器：队首提交文本（无排队时为空串）。

        ★ 2026-12：排队输入由单槽改为 FIFO 队列。旧调用方（editmsg 插件的
        finally 清理路径等）读写 ``_submitted_text`` 的语义保持不变：
        读 = 队首条目；写非空 = 作为唯一排队条目；写空串 = 清空整个排队队列
        （与 ``_input_ready`` 同步）。不加锁（调用方可能已持 ``self._lock``）。
        """
        return self._queued[0] if self._queued else ""

    @_submitted_text.setter
    def _submitted_text(self, value: str) -> None:
        self._queued.clear()
        if value:
            self._queued.append(value)
            self._input_ready.set()
        else:
            self._input_ready.clear()

    def get_queued_input(self) -> str | None:
        """获取一条排队输入（Enter 提交的文本，FIFO），无排队返回 None。"""
        with self._lock:
            if not self._queued:
                self._input_ready.clear()
                return None
            text = self._queued.popleft()
            if not self._queued:
                self._input_ready.clear()
            return text

    def has_queued_input(self) -> bool:
        """是否有排队输入等待处理。"""
        return self._input_ready.is_set()

    def take_interjections(self) -> list[str]:
        """取出并清空全部插话消息（Ctrl+Enter 生成中提交，FIFO 顺序）。

        供 Pipeline 每个模型调用步骤前调用（``agent.drain_interjections`` →
        本方法）：取到的文本追加为当前轮 user 消息（模型下一次请求即可看到）。
        无插话时返回空列表。
        """
        with self._lock:
            items = list(self._interjections)
            self._interjections.clear()
        return items

    def has_interjection(self) -> bool:
        """是否有待注入的插话消息（未注入前仍可被 round_end 兜底转排队）。"""
        with self._lock:
            return bool(self._interjections)

    def get_current_text(self) -> str:
        """获取当前正在输入的文本（不消费）。"""
        with self._lock:
            return self._buffer

    def reset(self, clear_queue: bool = True, clear_buffer: bool = True) -> None:
        """清空所有流式输入状态（缓冲区、提交文本、历史导航、搜索状态）。

        （中断标志 _interrupted 由 InputDispatcher.reset() 一并清除，
        本方法仅负责缓冲/队列状态。）

        Args:
            clear_queue: 是否同时清空未消费排队输入（``_submitted_text`` /
                ``_input_ready``）。False 用于特殊按键分发路径（非 editmsg/
                retry 的 action）——保留用户 Enter 提交后尚未被编排器消费的
                输入（P2 修复，2026-08-07）。
            clear_buffer: 是否清空编辑缓冲与光标（默认 True，既有语义）。
                False 用于 **ESC 中断**——保留用户正在编辑但尚未提交的内容
                （用户可见、可继续编辑），仅清理提交态/历史导航/搜索态。
        """
        with self._lock:
            if clear_buffer:
                self._buffer = ""
                self._cursor_pos = 0
            if clear_queue:
                self._queued.clear()
                # 插话消息与排队输入同属「已提交待处理」状态：clear_queue=True
                # 时一并清空（clear_queue=False 保留——如特殊按键分发路径）。
                # ESC 中断路径若存在未注入插话由 ``_do_interrupt`` 判定保留
                # （见 InputDispatcher._do_interrupt）。
                self._interjections.clear()
                self._input_ready.clear()
            self._history_idx = -1
            self._saved_input_before_history = ""
            self._search_query = ""
            self._search_matches = []
            self._search_idx = -1
            self._search_active = False
            self._search_saved_buffer = ""
            self._undo_stack.clear()
            self._redo_stack.clear()
            self._undo_coalesce_key = None

    def drain_all(self) -> tuple[list[str], str]:
        """排出所有流式输入状态：返回 (queued_texts, buffer_text)。

        queued_texts：全部排队提交（FIFO 顺序，空列表表示无排队输入——
        生成期间可累计多条，全部保留不丢弃）；buffer_text：未提交的编辑缓冲。

        BUG-T7：drain_all 清理 ``_input_ready`` 事件——消费后事件不残留 set
        状态（消除编排器对「事件已 set 但 submitted 已清空」的防御路径依赖）。
        """
        with self._lock:
            submitted = list(self._queued)
            self._queued.clear()
            buffer_text = self._buffer
            self._buffer = ""
            self._cursor_pos = 0
            self._history_idx = -1
            self._saved_input_before_history = ""
            self._search_query = ""
            self._search_matches = []
            self._search_idx = -1
            self._search_active = False
            self._search_saved_buffer = ""
            self._undo_stack.clear()
            self._redo_stack.clear()
            self._undo_coalesce_key = None
            self._input_ready.clear()
        return submitted, buffer_text

    def set_buffer(self, text: str) -> None:
        """设置缓冲区文本（用于预填），光标移到末尾。

        ★ 修复（2026-10）：预填文本（/editmsg 历史消息、历史文件等）可能含
        孤立 UTF-16 代理项——它无法以 UTF-8 编码，提交后会让会话自动保存 /
        请求序列化抛 ``UnicodeEncodeError``。写入缓冲前清洗（相邻代理对还原
        为完整码点，其余替换 U+FFFD）。
        """
        text = sanitize_surrogates(text)
        with self._lock:
            self._push_undo(None)
            self._buffer = text
            self._cursor_pos = len(text)
            self._history_idx = -1
            self._queued.clear()
            self._input_ready.clear()

    def get_history_indicator(self) -> str:
        """历史浏览状态指示器，非导航模式返回空字符串。"""
        return self._history_indicator

    # ═══════════════════════════════════════════════════════
    # 历史管理
    # ═══════════════════════════════════════════════════════

    @staticmethod
    def _unescape(line: str) -> str:
        """将文件中转义的换行/反斜杠还原（与 _append_history_locked 写盘逆序）。

        写盘（``_append_history_locked``）顺序：字面量反斜杠 ``\\`` →
        ``\\\\``（双重转义）→ 真实换行 ``\n`` → ``\\n``——文件编码约定：
        ``\\\\``=字面反斜杠、``\\n``=换行。读取按转义约定逆序还原：从左到右
        逐字符解析（``\\\\`` → ``\\``、``\\n`` → 换行、其余 ``\\x`` 保留
        ``\\``+``x``）——不能简单 ``replace("\\\\", "\\")`` 再
        ``replace("\\n", "\\n")``（``\\\\n`` 即字面量 \\n 会被误还原为换行）；
        逐字符解析同时兼容旧格式（旧历史文件 ``\\n`` 恒为换行；未双重转义的
        字面反斜杠按原样保留——不产生新的往返损坏）。

        P1-2（review）：修复前 ``line.replace("\\n", "\\n")`` 无条件替换——
        字面量反斜杠+n（如路径 ``C:\\new``）写盘时未双重转义，重启读取后被
        还原为真实换行（往返数据损坏）。
        """
        if "\\" not in line:
            return line
        out: list[str] = []
        i = 0
        n = len(line)
        while i < n:
            if line[i] == "\\" and i + 1 < n:
                nxt = line[i + 1]
                if nxt == "\\":
                    out.append("\\")
                    i += 2
                    continue
                if nxt == "n":
                    out.append("\n")
                    i += 2
                    continue
            out.append(line[i])
            i += 1
        return "".join(out)

    def load_history(self) -> None:
        """从 INPUT_HISTORY_FILE 加载历史行（多进程安全）。

        P3-1 修复：加 ``_lock`` 防御——原实现不加锁直接改写 ``_history``，
        仅靠文档约定装配期调用（render 线程启动前）；加锁后即使未来在运行
        期调用亦安全（锁内文件读取为装配期一次性成本，可接受）。

        ★ P2（review）：``_history_io is None`` 防御——构造签名
        ``history_io=None`` 为默认值，修复前直接 ``self._history_io.read()``
        抛 AttributeError（与 ``_append_history_locked`` 经 ``_safe_disk_append``
        的兜底不对称）。无 I/O 后端时直接返回（历史保持为空）。
        """
        if self._history_io is None:
            _logger.debug("load_history: 无 history_io 后端，跳过加载")
            return
        with self._lock:
            raw, locked = self._history_io.read()
            if not raw:
                return

            lines = raw.splitlines()
            if not lines:
                return

            # 第一趟 O(n)：记录每个条目在文件中的最后出现索引
            # ★ 2026-08-06 口径统一：条目**不 strip**（首尾空白保留）——写盘
            # （_append_history_locked → _append_to_history_file）不 strip，读取
            # 若 strip 会造成「提交 "  hello  " → 重启加载后 entry="hello"」的
            # 往返数据损坏（历史文件中的首尾空白被永久裁剪）。仅空白行判断用
            # strip（与 _append_history_locked 的 ``if not text.strip(): return``
            # 跳过纯空白输入一致）。
            latest: dict[str, int] = {}
            for i, line in enumerate(lines):
                if not line.strip():
                    continue
                entry = self._unescape(line)
                if not entry:
                    continue
                latest[entry] = i

            # 第二趟 O(n)：只保留最后出现的条目，保持原始顺序
            seen: set[str] = set()
            unique: list[str] = []
            for i, line in enumerate(lines):
                if not line.strip():
                    continue
                entry = self._unescape(line)
                if not entry:
                    continue
                if i == latest.get(entry) and entry not in seen:
                    unique.append(entry)
                    seen.add(entry)

            # 合并到现有内存历史
            # ★ 2026-08-06：截断取**最新**条目——`unique` 为文件顺序（旧→新），
            #   unique[:_MAX] 取的是最旧 N 条（历史文件唯一条目 >N 时最新历史
            #   重启后丢失，与 _append_history_locked 保留最新的语义不一致）。
            #   改为 unique[-_MAX:]（先取最新再反转成新→旧内存序）。
            # P2-4：统一使用实例属性 ``self._history_max_entries``（与
            # ``_append_history_locked`` 一致），消除模块常量/实例属性双真源。
            file_entries = unique[-self._history_max_entries:]
            if self._history:
                if file_entries:
                    existing = set(self._history)
                    for entry in reversed(file_entries):
                        if entry not in existing:
                            self._history.append(entry)
                            existing.add(entry)
                    self._history = self._history[:self._history_max_entries]
            else:
                self._history = list(reversed(file_entries))

            if locked:
                self._history_io.compact()

    # ═══════════════════════════════════════════════════════
    # 缓冲编辑操作（原 InputBuffer 内部方法 → 私有方法）
    # ═══════════════════════════════════════════════════════

    def _backspace(self) -> None:
        """退格：删除光标前一个字符（代理对整体钳制）。

        ★ P0-1（review 2026-08-06）：光标在行首（``_cursor_pos==0``）时退格
        为 no-op——修复前 ``text`` 仅在 ``if self._cursor_pos > 0:`` 分支内赋值，
        行首退格触发 ``self._echo(text)`` 的 ``UnboundLocalError``（TUI 输入
        崩溃）。``text`` 恒赋值（与 ``_left``/``_right``/``_delete_word_left``
        等边界处理一致）。
        """
        with self._lock:
            self._push_undo(("del",))
            if self._history_idx >= 0:
                self._history_idx = -1
            if self._cursor_pos > 0:
                pos = self._cursor_pos
                # P2-3：孤立代理整体钳制——完整代理对（高+低）不拆开删除：
                #   - 代理对跨光标（前邻高代理 + 后邻低代理）→ 删前 1 个
                #     与后 1 个（光标落在代理对中间时退格不切出孤立代理）；
                #   - 代理对整体在光标前（前邻低代理 + 再前高代理）→ 删 2 个。
                if (
                    pos < len(self._buffer)
                    and 0xD800 <= ord(self._buffer[pos - 1]) <= 0xDBFF
                    and 0xDC00 <= ord(self._buffer[pos]) <= 0xDFFF
                ):
                    self._buffer = (
                        self._buffer[:pos - 1] + self._buffer[pos + 1:]
                    )
                    self._cursor_pos = pos - 1
                else:
                    del_count = 1
                    if (
                        pos >= 2
                        and 0xDC00 <= ord(self._buffer[pos - 1]) <= 0xDFFF
                        and 0xD800 <= ord(self._buffer[pos - 2]) <= 0xDBFF
                    ):
                        del_count = 2
                    self._buffer = (
                        self._buffer[:pos - del_count]
                        + self._buffer[pos:]
                    )
                    self._cursor_pos -= del_count
            # P0-1：行首退格 no-op，text 恒赋值（防 UnboundLocalError）
            text = self._buffer
        self._echo(text)

    def _left(self) -> None:
        """左箭头：光标左移一格。"""
        with self._lock:
            if self._cursor_pos > 0:
                self._cursor_pos -= 1
            text = self._buffer
        self._echo(text)

    def _right(self) -> None:
        """右箭头：光标右移一格。"""
        with self._lock:
            if self._cursor_pos < len(self._buffer):
                self._cursor_pos += 1
            text = self._buffer
        self._echo(text)

    def _enter(self, append_history: Callable[[str], None] | None = None,
               *, interject: bool = False) -> None:
        """Enter：保存提交文本、标记就绪、清空缓冲区。

        Args:
            append_history: 历史追加回调。None 时使用自身 ``_append_history``；
                外观层注入其 ``_append_history`` 以保持测试对外观实例的
                ``patch.object(inp, "_append_history", ...)`` 拦截路径。
            interject: True 表示「插话」提交（Ctrl+Enter，生成中）——文本写入
                插话队列（``_interjections``，由 Pipeline 在下一个模型调用前
                注入本轮上下文），不写入排队输入、不置位 ``_input_ready``、
                不走斜杠命令直连。空文本不入插话队列（仅清理编辑态）。

        方向D 步骤14：反向历史搜索激活时（Ctrl+R），Enter 应用当前匹配到缓冲
        并退出搜索（不提交——bash 语义：接受匹配项到命令行继续编辑）。
        搜索分支优先于普通提交分支：搜索模式不提交、不受排队语义约束。
        """
        with self._lock:
            if self._search_active:
                # 搜索模式：应用当前匹配到缓冲并退出搜索（不提交）
                if self._search_matches and 0 <= self._search_idx < len(self._search_matches):
                    self._buffer = self._search_matches[self._search_idx]
                self._cursor_pos = len(self._buffer)
                self._search_query = ""
                self._search_matches = []
                self._search_idx = -1
                self._search_active = False
                self._search_saved_buffer = ""
                text = self._buffer
                applied_search = True
            else:
                # ★ 2026-12（用户需求）：不再在已有排队输入时早退丢弃——生成
                #   期间可连续 Enter 多条，全部按 FIFO 排队、逐条处理。
                text = self._buffer
                applied_search = False
                if interject:
                    # ★ 2026-12（用户需求：Ctrl+Enter 生成中插话）：入插话队列
                    #   （不打断当前生成，由 Pipeline 在下一个模型调用前注入
                    #   本轮上下文）；非空文本才入队（空提交不产生插话）。
                    if text:
                        self._interjections.append(text)
                    self._buffer = ""
                    self._cursor_pos = 0
                    if self._history_idx >= 0:
                        self._history_idx = -1
                    # 提交后新输入从空开始：清空撤销/重做栈
                    self._undo_stack.clear()
                    self._redo_stack.clear()
                    self._undo_coalesce_key = None
                else:
                    # ★ 命令直连（2026-10-22 用户需求）：斜杠命令经上层判定后
                    #   可直接调度执行，不写入排队输入（不进 MessageQueue）。
                    direct_submit = self._offer_direct_submit_locked(text)
                    if direct_submit:
                        # 命令已被上层接管：仅清理编辑态（历史/回显在锁外统一处理）
                        self._buffer = ""
                        self._cursor_pos = 0
                        if self._history_idx >= 0:
                            self._history_idx = -1
                        # 提交后新输入从空开始：清空撤销/重做栈
                        self._undo_stack.clear()
                        self._redo_stack.clear()
                        self._undo_coalesce_key = None
                    else:
                        self._queued.append(text)
                        self._buffer = ""
                        self._cursor_pos = 0
                        self._input_ready.set()
                        if self._history_idx >= 0:
                            self._history_idx = -1
                        # 提交后新输入从空开始：清空撤销/重做栈
                        self._undo_stack.clear()
                        self._redo_stack.clear()
                        self._undo_coalesce_key = None
        # P2（2026-08-07）：历史追加移出锁——``_append_history`` 内部
        # ``_HISTORY_DISK_WRITER.submit`` 获取 ``_submit_lock``；flush 并发
        # 持 ``_submit_lock`` 做同步文件 I/O 时，锁内 submit 阻塞 render 线程
        # （所有缓冲编辑冻结）。移出后 submit 阻塞不再影响 ``_lock``。
        # 线程安全说明：``_history`` 内存更新（``_append_history``
        # 内部）仅 render 线程路径访问（_up/_down/search/load_history 均为
        # render/装配期调用），无跨线程竞态。
        if not applied_search:
            if append_history is not None:
                append_history(text)
            else:
                self._append_history(text)
        if applied_search:
            self._echo(text)
        else:
            self._echo("")

    def _offer_direct_submit_locked(self, text: str) -> bool:
        """提交前询问上层是否直连处理该斜杠命令（调用方须持 ``self._lock``）。

        回调只做策略判断 + 线程安全调度，必须快速返回；不得回调本编辑器
        方法。返回 True 表示命令已被上层接管（不进入排队输入）。
        """
        cb = self._direct_submit_callback
        if cb is None or not text.startswith("/"):
            return False
        try:
            return bool(cb(text))
        except Exception:
            _logger.warning(
                "直连命令判定回调异常，按普通提交处理", exc_info=True,
            )
            return False

    # ═══════════════════════════════════════════════════════
    # 反向历史搜索（方向D 步骤14，Ctrl+R 配置门控）
    # ═══════════════════════════════════════════════════════

    def search_enter(self, query: str) -> bool:
        """进入反向历史搜索：对 ``_history`` 过滤 ``query in entry`` 建立匹配列表。

        Args:
            query: 搜索查询（进入搜索时的缓冲文本）。查询为空时不进入。

        Returns:
            True — 已进入搜索模式（无论是否有匹配）；False — 查询为空未进入。
        """
        if not query:
            return False
        with self._lock:
            self._search_query = query
            self._search_matches = [
                entry for entry in self._history if query in entry
            ]
            # 最近匹配优先（_history[0] 为最新）
            self._search_idx = 0 if self._search_matches else -1
            self._search_active = True
            self._search_saved_buffer = self._buffer
        return True

    def search_next(self) -> str:
        """循环移动到下一匹配（更旧），返回当前匹配文本。"""
        with self._lock:
            if self._search_matches:
                self._search_idx = (self._search_idx + 1) % len(self._search_matches)
                return self._search_matches[self._search_idx]
            return ""

    def search_prev(self) -> str:
        """循环移动到上一匹配（更新），返回当前匹配文本。"""
        with self._lock:
            if self._search_matches:
                self._search_idx = (self._search_idx - 1) % len(self._search_matches)
                return self._search_matches[self._search_idx]
            return ""

    def search_exit(self, apply: bool = False) -> str:
        """退出搜索：apply=True 用当前匹配替换缓冲；否则恢复进入搜索前的缓冲。

        P3-5：apply=True 且**无匹配**时也恢复 ``_search_saved_buffer``（修复前
        无匹配时 buffer 保持搜索期间用户编辑后的文本，语义不明确）——无匹配可
        应用 → 行为与 apply=False 一致（恢复进入搜索前的缓冲）。

        P3-18：搜索查询固定为进入搜索时的缓冲（``search_enter(query)`` 记录）；
        搜索期间新输入不更新查询，Enter 应用匹配会覆盖搜索期间新输入（计划内
        简化设计）。

        Returns:
            退出后的缓冲文本。
        """
        with self._lock:
            if apply and self._search_matches and 0 <= self._search_idx < len(self._search_matches):
                self._buffer = self._search_matches[self._search_idx]
            else:
                # apply=True 且无匹配 → 恢复进入搜索前的缓冲（P3-5）
                self._buffer = self._search_saved_buffer
            self._cursor_pos = len(self._buffer)
            self._search_query = ""
            self._search_matches = []
            self._search_idx = -1
            self._search_active = False
            self._search_saved_buffer = ""
            text = self._buffer
        self._echo(text)
        return text

    def is_search_active(self) -> bool:
        """是否处于反向历史搜索模式。"""
        return self._search_active

    def _append_history(self, text: str) -> None:
        """保存输入到历史（写盘部分异步执行）。

        ★ 2026-10：方法名由 ``_append_history_locked`` 更正——实际在
        ``_enter`` 的 ``with self._lock`` 块**外**调用（锁外提交后台写盘避免
        render 线程阻塞），旧名与锁纪律相悖。``_history`` 内存更新仅 render/
        装配期单线程访问（_up/_down/search/load_history 同线程），无跨线程竞态。

        历史写盘决策（方向A 步骤1 评估，2026-07-31）：保持每 Enter 调用一次
        ``_append_to_history_file``（**保持现状**）——批量化会引入崩溃时历史丢失
        风险与退出冲刷复杂度，收益低，故不批量化。

        方向3（Enter fsync 阻塞渲染修复）：``_append_history`` 在渲染线程
        持锁被 ``_enter`` 调用，原实现内同步执行 ``os.fsync``（Termux ext4
        10-100ms）阻塞渲染帧与所有锁竞争路径——写盘迁移到后台 daemon 线程
        （``_safe_disk_append``），锁内仅更新内存历史（零阻塞）。
        """
        if not text.strip():
            return
        if text in self._history:
            self._history.remove(text)
        self._history.insert(0, text)
        if len(self._history) > self._history_max_entries:
            self._history = self._history[:self._history_max_entries]
        escaped = text.replace("\\", "\\\\").replace("\n", "\\n")
        # P1-2（review）：写盘双重转义——字面量反斜杠 ``\\`` → ``\\\\`` 后
        # 再转义真实换行 ``\n`` → ``\\n``。修复前仅转义换行，字面量反斜杠+n
        # （如路径 ``C:\new``）写盘后读取（旧 _unescape 无条件
        # ``replace("\\n", "\n")``）被还原为真实换行（往返数据损坏）。
        # ★ review 方向：写盘迁移到共享串行后台 writer（单 daemon 线程 +
        # 有界队列），替代每 Enter 创建 daemon 线程（线程创建开销/磁盘竞争）。
        # 权衡见 _HistoryDiskWriter 注释：不改变「不批量化」决策。
        _HISTORY_DISK_WRITER.submit(self._history_io, escaped)

    #: 兼容旧私有名（外部/测试可能仍引用）；新代码用 ``_append_history``。
    _append_history_locked = _append_history

    def _up(self) -> None:
        """上箭头：多行上移一行；首行或单行回退到历史浏览。"""
        # ── 阶段1：多行光标上移 ──
        text = None
        with self._lock:
            if '\n' in self._buffer:
                before_cursor = self._buffer[:self._cursor_pos]
                cur_line = before_cursor.count('\n')
                if cur_line > 0:
                    lines = self._buffer.split('\n')
                    pos = sum(len(lines[i]) + 1 for i in range(cur_line))
                    col = self._cursor_pos - pos
                    # ★ 2026-08-06 钳制防御：光标落在当前行换行符上时 col 可
                    #   越界（多行文本以 \n 结尾场景），钳制到当前行长度
                    #   [0, cur_len]，防止 min(col, prev_len) 产生错误位置。
                    cur_len = len(lines[cur_line])
                    if col < 0 or col > cur_len:
                        col = min(max(col, 0), cur_len)
                    prev_start = sum(len(lines[i]) + 1 for i in range(cur_line - 1))
                    prev_len = len(lines[cur_line - 1])
                    self._cursor_pos = prev_start + min(col, prev_len)
                    text = self._buffer
        if text is not None:
            self._echo(text)
            return

        # ── 阶段2：单行或首行 → 历史浏览 ──
        with self._lock:
            if not self._history:
                return
            self._push_undo(("history",))
            if self._history_idx < 0:
                self._saved_input_before_history = self._buffer
                self._history_idx = 0
            elif self._history_idx < len(self._history) - 1:
                self._history_idx += 1
            self._buffer = self._history[self._history_idx]
            self._cursor_pos = len(self._buffer)
            text = self._buffer
        self._echo(text)

    def _home(self) -> None:
        """Home：光标移到当前逻辑行首。

        方向2（_history_idx 重置修复）：历史浏览中按 Home 退出历史导航——
        与其他编辑方法（_backspace/_delete/_delete_word_left/_kill_to_bol/
        _kill_to_eol）一致，防止后续编辑污染历史导航状态。
        """
        with self._lock:
            if self._history_idx >= 0:
                self._history_idx = -1
            if '\n' in self._buffer:
                before_cursor = self._buffer[:self._cursor_pos]
                last_nl = before_cursor.rfind('\n')
                self._cursor_pos = last_nl + 1
            else:
                self._cursor_pos = 0
            text = self._buffer
        self._echo(text)

    def _end(self) -> None:
        """End：光标移到当前逻辑行尾。

        方向2（_history_idx 重置修复）：历史浏览中按 End 退出历史导航（同
        _home 修复语义）。
        """
        with self._lock:
            if self._history_idx >= 0:
                self._history_idx = -1
            if '\n' in self._buffer:
                after_cursor = self._buffer[self._cursor_pos:]
                next_nl = after_cursor.find('\n')
                if next_nl >= 0:
                    self._cursor_pos = self._cursor_pos + next_nl
                else:
                    self._cursor_pos = len(self._buffer)
            else:
                self._cursor_pos = len(self._buffer)
            text = self._buffer
        self._echo(text)

    def _word_left(self) -> None:
        """Ctrl+左：向左跳一个词。

        方向2（_history_idx 重置修复）：历史浏览中按 Ctrl+左 退出历史导航（同
        _home 修复语义）。

        2026-08-14：词边界扫描提取至 ``_prev_word_start``（语义逐行等价）。
        """
        with self._lock:
            if self._history_idx >= 0:
                self._history_idx = -1
            if self._cursor_pos <= 0:
                text = self._buffer
            else:
                self._cursor_pos = self._prev_word_start(
                    self._buffer, self._cursor_pos,
                )
                text = self._buffer
        self._echo(text)

    def _word_right(self) -> None:
        """Ctrl+右：向右跳一个词。

        方向2（_history_idx 重置修复）：历史浏览中按 Ctrl+右 退出历史导航（同
        _home 修复语义）。

        2026-08-14：词边界扫描提取至 ``_next_word_start``（语义逐行等价）。
        """
        with self._lock:
            if self._history_idx >= 0:
                self._history_idx = -1
            n = len(self._buffer)
            if self._cursor_pos >= n:
                text = self._buffer
            else:
                self._cursor_pos = self._next_word_start(
                    self._buffer, self._cursor_pos,
                )
                text = self._buffer
        self._echo(text)

    def _delete_word_right(self) -> None:
        """Alt+D：删除光标后的一个词（readline kill-word 语义）。

        对称于 ``_delete_word_left``（Ctrl+W）：跳过光标后的非词字符，再跳过
        一个词字符，删除 [光标, 词尾) 区间。方向2（_history_idx 重置修复）：
        历史浏览中按 Alt+D 退出历史导航（与其他编辑方法一致）。

        2026-08-14：词边界扫描提取至 ``_next_word_end``（语义逐行等价）。
        """
        with self._lock:
            self._push_undo(("word",))
            if self._history_idx >= 0:
                self._history_idx = -1
            if self._cursor_pos >= len(self._buffer):
                text = self._buffer
            else:
                word_end = self._next_word_end(
                    self._buffer, self._cursor_pos,
                )
                self._buffer = (
                    self._buffer[:self._cursor_pos]
                    + self._buffer[word_end:]
                )
                text = self._buffer
        self._echo(text)

    def _down(self) -> None:
        """下箭头：多行下移一行；尾行或单行回退到历史浏览。"""
        # ── 阶段1：多行光标下移 ──
        text = None
        with self._lock:
            if '\n' in self._buffer:
                before_cursor = self._buffer[:self._cursor_pos]
                cur_line = before_cursor.count('\n')
                lines = self._buffer.split('\n')
                if cur_line < len(lines) - 1:
                    pos = sum(len(lines[i]) + 1 for i in range(cur_line))
                    col = self._cursor_pos - pos
                    # ★ 2026-08-06 钳制防御：与 _up 对称——col 越界时钳制到
                    #   当前行长度 [0, cur_len]。
                    cur_len = len(lines[cur_line])
                    if col < 0 or col > cur_len:
                        col = min(max(col, 0), cur_len)
                    next_start = sum(len(lines[i]) + 1 for i in range(cur_line + 1))
                    next_len = len(lines[cur_line + 1])
                    self._cursor_pos = next_start + min(col, next_len)
                    text = self._buffer
        if text is not None:
            self._echo(text)
            return

        # ── 阶段2：尾行或单行 → 历史浏览 ──
        with self._lock:
            if not self._history or self._history_idx < 0:
                return
            self._push_undo(("history",))
            if self._history_idx > 0:
                self._history_idx -= 1
                self._buffer = self._history[self._history_idx]
            else:
                self._history_idx = -1
                self._buffer = self._saved_input_before_history
            self._cursor_pos = len(self._buffer)
            text = self._buffer
        self._echo(text)

    def _delete(self) -> None:
        """Del：删除光标后的字符（代理对整体钳制）。

        ★ P0-2（review 2026-08-06）：光标在行尾（``_cursor_pos >= len``）时
        Del 为 no-op——修复前 ``text`` 仅在 ``if self._cursor_pos < n:`` 分支
        内赋值，行尾删除触发 ``self._echo(text)`` 的 ``UnboundLocalError``
        （TUI 输入崩溃）。``text`` 恒赋值（与 ``_delete_word_left`` 等边界
        处理一致）。
        """
        with self._lock:
            self._push_undo(("del",))
            if self._history_idx >= 0:
                self._history_idx = -1
            n = len(self._buffer)
            if self._cursor_pos < n:
                pos = self._cursor_pos
                # P2-3：孤立代理整体钳制——完整代理对（高+低）不拆开删除：
                #   - 代理对跨光标（前邻高代理 + 后邻低代理）→ 删前 1 个
                #     与后 1 个（光标落在代理对中间时删除不切出孤立代理）；
                #   - 代理对整体在光标后（后邻高代理 + 再后低代理）→ 删 2 个。
                if (
                    pos > 0
                    and 0xD800 <= ord(self._buffer[pos - 1]) <= 0xDBFF
                    and 0xDC00 <= ord(self._buffer[pos]) <= 0xDFFF
                ):
                    self._buffer = (
                        self._buffer[:pos - 1] + self._buffer[pos + 1:]
                    )
                    # 删除的是光标前的高代理 + 光标处的低代理，光标须随
                    # 「前一个字符」一并前移一位（与 _backspace 同分支对齐；
                    # 修复前光标停在原位 → 后续编辑偏移/越界）。
                    self._cursor_pos = pos - 1
                else:
                    del_count = 1
                    if (
                        pos + 1 < n
                        and 0xD800 <= ord(self._buffer[pos]) <= 0xDBFF
                        and 0xDC00 <= ord(self._buffer[pos + 1]) <= 0xDFFF
                    ):
                        del_count = 2
                    self._buffer = (
                        self._buffer[:pos] + self._buffer[pos + del_count:]
                    )
            # P0-2：行尾 Del no-op，text 恒赋值（防 UnboundLocalError）
            text = self._buffer
        self._echo(text)

    def _delete_word_left(self) -> None:
        """Ctrl+W / Alt+Backspace：删除光标前的一个词。

        2026-08-14：词边界扫描提取至 ``_prev_word_start``（语义逐行等价）。
        """
        with self._lock:
            self._push_undo(("word",))
            if self._history_idx >= 0:
                self._history_idx = -1
            if self._cursor_pos <= 0:
                text = self._buffer
            else:
                word_start = self._prev_word_start(
                    self._buffer, self._cursor_pos,
                )
                self._buffer = (
                    self._buffer[:word_start]
                    + self._buffer[self._cursor_pos:]
                )
                self._cursor_pos = word_start
                text = self._buffer
        self._echo(text)

    def _kill_to_bol(self) -> None:
        """Ctrl+U：删除光标到当前逻辑行首。"""
        with self._lock:
            self._push_undo(None)
            if self._history_idx >= 0:
                self._history_idx = -1
            if self._cursor_pos <= 0:
                text = self._buffer
            else:
                before_cursor = self._buffer[:self._cursor_pos]
                last_nl = before_cursor.rfind('\n')
                line_start = last_nl + 1
                self._buffer = (
                    self._buffer[:line_start]
                    + self._buffer[self._cursor_pos:]
                )
                self._cursor_pos = line_start
                text = self._buffer
        self._echo(text)

    def _kill_to_eol(self) -> None:
        """Ctrl+K：删除光标到当前逻辑行尾。"""
        with self._lock:
            self._push_undo(None)
            if self._history_idx >= 0:
                self._history_idx = -1
            n = len(self._buffer)
            if self._cursor_pos >= n:
                text = self._buffer
            else:
                after_cursor = self._buffer[self._cursor_pos:]
                next_nl = after_cursor.find('\n')
                if next_nl >= 0:
                    line_end = self._cursor_pos + next_nl
                else:
                    line_end = n
                self._buffer = (
                    self._buffer[:self._cursor_pos]
                    + self._buffer[line_end:]
                )
                text = self._buffer
        self._echo(text)

    @property
    def _history_indicator(self) -> str:
        """历史浏览状态指示器。"""
        if self._history_idx < 0:
            return ""
        total = len(self._history)
        current = self._history_idx + 1
        return f" [历史 {current}/{total}]"

    def _echo(self, text: str) -> None:
        """调用回显回调。"""
        with self._lock:
            pos = self._cursor_pos
            indicator = self._history_indicator
            if indicator:
                display_text = text + indicator
            else:
                display_text = text
        cb = self._echo_callback
        if cb is not None:
            try:
                cb(display_text, pos)
            except Exception:
                _logger.debug("_echo 回显回调失败", exc_info=True)

    # ═══════════════════════════════════════════════════════
    # 事件等待（方向A 步骤2：_input_ready 事件化）
    # ═══════════════════════════════════════════════════════

    def wait_until_ready(self, timeout: float | None = None) -> bool:
        """等待输入就绪事件（``_input_ready``）被设置。

        threading.Event 线程安全：``_enter`` 在 render 线程 set，
        等待方在 ``asyncio.to_thread`` worker 线程 wait，跨线程/跨 asyncio 兼容。

        Args:
            timeout: 超时秒数；None 表示无限等待。

        Returns:
            True — 事件已设置（可安全调用 ``get_queued_input`` 取文本）；
            False — 超时。
        """
        return self._input_ready.wait(timeout)


__all__ = ["InputBufferEditor", "_safe_disk_append", "_HistoryDiskWriter", "_HISTORY_DISK_WRITER"]
