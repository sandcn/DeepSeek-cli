"""terminal — 终端能力控制（备用屏/括号粘贴/鼠标/标题/光标形状/超链接 + raw 模式）。

React Ink 官方 API 对齐与框架扩展的**单一真源**：所有终端能力协商序列在此
集中定义（禁止散落魔法字符串），供 ``render()`` 选项、``InkSession`` 生命周期
与组件 hooks（useStdin/usePaste/useMouseInput）共享。

职责：
  - ``MODES`` / ``TerminalModeManager`` — 可开关终端模式的序列对 + 幂等状态
    管理（启用写入、退出还原；重复调用无副作用）。
  - ``RawModeController`` — 终端 raw/cbreak 模式切换（termios 不可用时降级为
    不支持，不抛异常）。
  - ``hyperlink()`` — OSC 8 超链接包裹（终端可点击 URL）。
  - ``linkify_urls()`` — 从纯文本中识别 URL 并转 StyledRun 列表（含链接）。
  - ``window_title_sequence()`` / ``cursor_shape_sequence()`` — OSC 0 / DECSCUSR。
  - ``strip_sequences()`` — 尽力剥离控制序列（供不支持能力的终端降级）。

依赖方向：本模块 → 标准库 + ``output``（StyledRun）；不反向依赖任何 ink 模块
（``__init__`` re-export 保持在门面层）。
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import threading
import time
from typing import Any, Callable, Iterable

from .output import StyledRun, hyperlink as _hyperlink

_logger = logging.getLogger(__name__)

#: RawModeController 的 Windows 控制台模式哨兵（``_saved`` 既可能是 termios
#: 属性列表，也可能是本标记——用于 disable 时选择还原路径）。
_WIN_CONSOLE_RAW = object()

# ═══════════════════════════════════════════════════════════
# 终端模式序列（唯一真源）
# ═══════════════════════════════════════════════════════════

#: 备用屏缓冲（DECSET/DECRST ?1049）——进入时清屏并保存原屏幕内容，退出还原。
_ALT_SCREEN_ON = "\x1b[?1049h\x1b[H"
_ALT_SCREEN_OFF = "\x1b[?1049l"

#: 括号粘贴模式（bracketed paste，DECSET ?2004）——粘贴内容以
#: ``ESC[200~ ... ESC[201~`` 包裹整段到达，不会被拆成逐字符按键。
_BRACKETED_PASTE_ON = "\x1b[?2004h"
_BRACKETED_PASTE_OFF = "\x1b[?2004l"

#: 鼠标上报（SGR 扩展坐标 + 1000 基本上报 + 1002 拖拽上报）。
_MOUSE_ON = "\x1b[?1000h\x1b[?1002h\x1b[?1006h"
_MOUSE_OFF = "\x1b[?1006l\x1b[?1002l\x1b[?1000l"

#: kitty 键盘协议（disambiguateEscapeCodes，flags=1，``CSI > 1 u`` / 弹出
#: ``CSI < u``）——启用后带修饰键的按键以 CSI u 上报（Ctrl+Enter →
#: ``\x1b[13;5u``），是区分 Ctrl+Enter 与普通 Enter（生成中「插话」）的
#: 终端标准途径；仅当终端应答支持该标志时才启用（见 InkSession 探测）。
_KITTY_KEYBOARD_ON = "\x1b[>1u"
_KITTY_KEYBOARD_OFF = "\x1b[<u"

#: xterm modifyOtherKeys（``CSI > 4 ; 2 m`` / 关闭 ``CSI > 4 ; 0 m``）——
#: kitty 键盘协议的**通用回退**（mintty 2.9.6 等终端不支持 ``CSI ? u`` 查询
#: 与 kitty 协议，但支持 xterm modifyOtherKeys）：开启后带修饰键的按键以
#: CSI u 上报（mintty 实测 Ctrl+Enter → ``\x1b[13;5u``、Ctrl+字母 →
#: ``\x1b[<ascii>;5u``、Ctrl+/ → ``\x1b[47;5u``；普通字母/Enter/Tab/Esc/
#: 方向键/Home/Delete/Backspace/Shift+Tab/F1 编码不变），输入层据此区分
#: Ctrl+Enter 与普通 Enter（生成中「插话」）。不支持该序列的终端忽略之。
_MODIFY_OTHER_KEYS_ON = "\x1b[>4;2m"
_MODIFY_OTHER_KEYS_OFF = "\x1b[>4;0m"

#: 光标形状（DECSCUSR）——值遵循 xterm 约定。
CURSOR_SHAPES = {
    "default": 0,
    "block": 1,
    "block_blink": 2,
    "bar": 5,
    "bar_blink": 6,
    "underline": 3,
    "underline_blink": 4,
}

#: 可开关终端模式表：名称 → (启用序列, 禁用序列)。新增能力只需加条目。
MODES: dict[str, tuple[str, str]] = {
    "alternateScreen": (_ALT_SCREEN_ON, _ALT_SCREEN_OFF),
    "bracketedPaste": (_BRACKETED_PASTE_ON, _BRACKETED_PASTE_OFF),
    "mouse": (_MOUSE_ON, _MOUSE_OFF),
    "kittyKeyboard": (_KITTY_KEYBOARD_ON, _KITTY_KEYBOARD_OFF),
    "modifyOtherKeys": (_MODIFY_OTHER_KEYS_ON, _MODIFY_OTHER_KEYS_OFF),
}


def window_title_sequence(title: str) -> str:
    """OSC 0 窗口/图标标题序列（控制字符剥离，防序列注入）。"""
    safe = re.sub(r"[\x00-\x1f\x7f]", "", str(title))
    return f"\x1b]0;{safe}\x07"


def cursor_shape_sequence(shape: Any) -> str:
    """DECSCUSR 光标形状序列（未知形状回退 ``default``）。"""
    if isinstance(shape, str):
        value = CURSOR_SHAPES.get(shape, CURSOR_SHAPES["default"])
    else:
        try:
            value = int(shape)
        except (TypeError, ValueError, OverflowError):
            value = 0
        if value not in set(CURSOR_SHAPES.values()):
            value = 0
    return f"\x1b[{value} q"


# ═══════════════════════════════════════════════════════════
# OSC 8 超链接
# ═══════════════════════════════════════════════════════════

#: URL 识别（终端超链接自动转换用）：http/https/ftp + www. 前缀裸域名。
_URL_RE = re.compile(
    r"(?:https?|ftp)://[^\s<>\x00-\x1f\x7f]+"
    r"|www\.[^\s<>\x00-\x1f\x7f]+",
    re.IGNORECASE,
)

#: URL 尾部常被误吞的标点（句末句号/逗号/右括号等）——识别时回退。
_TRAILING_PUNCT = ".,;:!?)]}'\"»"


def _normalize_url(url: str) -> str:
    """补全裸域名 URL 的协议前缀（``www.x.com`` → ``http://www.x.com``）。"""
    if url.lower().startswith("www."):
        return "http://" + url
    return url


def hyperlink(url: str, text: str) -> str:
    """把 ``text`` 包裹为指向 ``url`` 的 OSC 8 超链接（终端可点击）。

    ★ 实现位于输出模型 ``output.hyperlink``（``StyledRun.render`` 直接调用，
    避免 ``output → terminal`` 反向依赖）；此处 re-export 供本模块门面使用。
    """
    return _hyperlink(url, text)


def _split_trailing_punct(url: str) -> tuple[str, str]:
    """把 URL 尾部的标点拆出（返回 ``(url, trailing)``）。"""
    cut = len(url)
    while cut > 0 and url[cut - 1] in _TRAILING_PUNCT:
        cut -= 1
    return url[:cut], url[cut:]


def linkify_runs(text: str, style: Any = None, link_style: Any = None) -> list[StyledRun]:
    """把纯文本按 URL 切分为 StyledRun 列表（URL 片段携带 link 字段）。

    Args:
        text: 纯文本（不含 ANSI 序列）。
        style: 非 URL 片段的样式（None 表示无样式）。
        link_style: URL 片段的样式（None 时继承 ``style``）。

    Returns:
        StyledRun 列表（拼接后与原文等值；URL 片段 ``link`` 为对应 URL）。
    """
    out: list[StyledRun] = []
    cursor = 0
    for match in _URL_RE.finditer(text):
        start, end = match.span()
        url, trailing = _split_trailing_punct(match.group(0))
        if not url:
            continue
        if start > cursor:
            out.append(StyledRun(text[cursor:start], style))
        out.append(
            StyledRun(url, link_style if link_style is not None else style, _normalize_url(url))
        )
        if trailing:
            out.append(StyledRun(trailing, style))
        cursor = end
    if cursor < len(text):
        out.append(StyledRun(text[cursor:], style))
    return out


def attach_links(runs: list[StyledRun], link_style: Any = None) -> list[StyledRun]:
    """为 runs 中的 URL 子串附加 OSC 8 超链接（无 URL 时原样返回同引用）。

    快速守卫：任一 run 文本不含 ``http``/``ftp``/``www.`` 时**直接返回原列表
    引用**（渲染热路径零开销、零对象分配，身份缓存/行级 diff 短路不受影响）。
    含 URL 的 run 被重切为「前缀 + 带 link 的 URL + 后缀」若干 run（样式不变，
    仅 URL 片段携带 ``link``）。

    Args:
        runs: 原始 StyledRun 列表。
        link_style: URL 片段样式（None=沿用该 run 自身样式）。

    Returns:
        StyledRun 列表（无 URL 时与入参同一对象）。
    """
    if not runs:
        return runs
    hit = False
    for run in runs:
        text = run.text
        if ("http" in text or "ftp" in text or "www." in text) and run.link is None:
            hit = True
            break
    if not hit:
        return runs
    out: list[StyledRun] = []
    for run in runs:
        text = run.text
        if run.link is None and ("http" in text or "ftp" in text or "www." in text):
            out.extend(
                linkify_runs(text, run.style, link_style if link_style is not None else run.style)
            )
        else:
            out.append(run)
    return out


def linkify_text(text: str) -> str:
    """把纯文本中的 URL 直接替换为 OSC 8 超链接（返回 ANSI 字符串）。

    裸域名（``www.``）补 ``http://`` 协议前缀；URL 尾部标点保留在链接之外。
    """
    def _sub(match) -> str:
        url, trailing = _split_trailing_punct(match.group(0))
        return hyperlink(_normalize_url(url), url) + trailing

    return _URL_RE.sub(_sub, text)


# ═══════════════════════════════════════════════════════════
# 终端模式管理
# ═══════════════════════════════════════════════════════════


class TerminalModeManager:
    """终端模式开关管理（启用写入 + 幂等还原）。

    线程安全性：所有公开方法在内部锁内写流（渲染线程与外部清理线程可能
    并发调用 disable_all）。
    """

    def __init__(self, stream: Any = None, is_tty: Callable[[], bool] | None = None) -> None:
        self._stream = stream
        self._is_tty_fn = is_tty
        self._enabled: set[str] = set()
        import threading

        self._lock = threading.Lock()

    def set_stream(self, stream: Any) -> None:
        self._stream = stream

    def _writable(self) -> bool:
        stream = self._stream
        if stream is None:
            return False
        if self._is_tty_fn is not None:
            try:
                return bool(self._is_tty_fn())
            except Exception:
                _logger.debug("终端能力判定异常", exc_info=True)
                return False
        try:
            return bool(stream.isatty())
        except (AttributeError, ValueError, OSError):
            # 无 isatty（StringIO 等）——仍允许写序列（测试/重定向场景），
            # 与官方 ink 一致：非 TTY 下序列无害。
            return True

    def _write(self, data: str) -> None:
        stream = self._stream
        if stream is None:
            return
        try:
            stream.write(data)
            flush = getattr(stream, "flush", None)
            if flush is not None:
                flush()
        except (OSError, ValueError, AttributeError):
            _logger.debug("终端模式序列写入失败", exc_info=True)

    def enable(self, mode: str) -> bool:
        """启用模式（未知模式/已启用/非 TTY 返回 False，不重复写序列）。"""
        pair = MODES.get(mode)
        if pair is None:
            return False
        with self._lock:
            if mode in self._enabled:
                return False
            if not self._writable():
                return False
            self._write(pair[0])
            self._enabled.add(mode)
            return True

    def disable(self, mode: str) -> bool:
        """禁用模式（未启用时无操作，幂等）。"""
        pair = MODES.get(mode)
        if pair is None:
            return False
        with self._lock:
            if mode not in self._enabled:
                return False
            self._write(pair[1])
            self._enabled.discard(mode)
            return True

    def is_enabled(self, mode: str) -> bool:
        with self._lock:
            return mode in self._enabled

    def disable_all(self) -> None:
        """还原全部已启用模式（退出/清理路径调用，幂等）。"""
        for mode in list(MODES):
            self.disable(mode)

    def write_raw(self, data: str) -> None:
        """直接写入任意控制序列（窗口标题/光标形状等一次性能力）。"""
        with self._lock:
            if not self._writable():
                return
            self._write(data)


# ═══════════════════════════════════════════════════════════
# raw 模式
# ═══════════════════════════════════════════════════════════


class RawModeController:
    """stdin raw/cbreak 模式控制器（不可用时安全降级）。

    ``enable()`` 保存进入前属性，``disable()`` 还原；重复调用幂等。
    POSIX/Cygwin 下与 ``tty.setcbreak`` 语义一致（关 ICANON/ECHO，保留
    信号处理）；原生 Windows 控制台经 ``SetConsoleMode`` 关闭行缓冲/
    回显/系统 Ctrl+C 处理（见 ``src.tui._win_console``）。
    """

    def __init__(self, fd: int | None = None) -> None:
        self._fd = fd
        self._saved: Any = None

    @property
    def supported(self) -> bool:
        """当前平台/fd 是否支持 raw 模式切换。"""
        if self._fd is None:
            return False
        try:
            from src._compat_termios import HAS_TERMIOS

            if not HAS_TERMIOS:
                # ★ 原生 Windows：termios 不可用，但控制台句柄（fd 0）可经
                #   SetConsoleMode 进入 raw（关闭行缓冲/回显/系统 Ctrl+C
                #   处理）——输入由 src.tui._win_console 的 ReadConsoleInputW
                #   路径读取。非控制台（重定向/管道）仍返回 False。
                if int(self._fd) != 0:
                    return False
                from src.tui import _win_console

                return _win_console.supported()
            return bool(os.isatty(self._fd))
        except Exception:
            _logger.debug("raw 模式支持判定异常", exc_info=True)
            return False

    def enable(self) -> bool:
        """进入 raw/cbreak 模式（成功记录原属性，返回是否生效）。"""
        if self._saved is not None:
            return True
        if not self.supported:
            return False
        if self._fd is None:  # supported 已确保 fd 有效；显式收窄（防御）
            return False
        try:
            from src._compat_termios import HAS_TERMIOS, termios, termios_lock, tty

            if not HAS_TERMIOS:
                from src.tui import _win_console

                if not _win_console.enable_raw():
                    return False
                self._saved = _WIN_CONSOLE_RAW
                return True
            fd = int(self._fd)
            # ★ termios 读-改-写序列互斥（见 src/_compat_termios 模块
            #   docstring）：与 EscapeMonitor 的 cbreak 设置 / 首帧 CPR 光标行
            #   查询 / kitty 能力查询串行化，避免交错恢复用陈旧快照覆盖。
            with termios_lock():
                saved = termios.tcgetattr(fd)
                tty.setcbreak(fd)
        except Exception:
            _logger.debug("进入 raw 模式失败", exc_info=True)
            return False
        self._saved = saved
        return True

    def disable(self) -> bool:
        """还原 raw 模式（未进入时无操作）。"""
        if self._saved is None:
            return False
        if self._saved is _WIN_CONSOLE_RAW:
            self._saved = None
            try:
                from src.tui import _win_console

                _win_console.disable_raw()
            except Exception:
                _logger.debug("还原 Windows 控制台模式失败", exc_info=True)
            return True
        if self._fd is None:  # 无有效 fd：无可还原（防御）
            self._saved = None
            return False
        try:
            from src._compat_termios import termios, termios_lock

            # ★ 同 enable：恢复序列持 TERMIOS_LOCK（防交错覆盖）。
            with termios_lock():
                termios.tcsetattr(int(self._fd), termios.TCSADRAIN, self._saved)
        except Exception:
            _logger.debug("还原 raw 模式失败", exc_info=True)
        finally:
            self._saved = None
        return True

    @property
    def active(self) -> bool:
        return self._saved is not None


# ═══════════════════════════════════════════════════════════
# 控制序列剥离（不支持能力时的降级渲染）
# ═══════════════════════════════════════════════════════════

#: OSC 序列（含 OSC 8 超链接）/ CSI 序列 / 双字符转义。
_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CSI_RE = re.compile(r"\x1b\[[\x20-\x3F]*[@-~]")
_ESC_RE = re.compile(r"\x1b[@-Z\\-_]")


def strip_sequences(text: str) -> str:
    """剥离控制序列（OSC/CSI/ESC）返回纯文本。"""
    if "\x1b" not in text:
        return text
    return _ESC_RE.sub("", _CSI_RE.sub("", _OSC_RE.sub("", text)))


def capability_report(modes: Iterable[str]) -> dict[str, bool]:
    """给定模式名列表，返回「是否被本模块识别」的报告（诊断用）。"""
    return {name: name in MODES for name in modes}


# ═══════════════════════════════════════════════════════════
# 终端尺寸缓存（框架默认实现；应用可注入 TerminalWidthCache 替换）
# ═══════════════════════════════════════════════════════════

class TerminalSizeCache:
    """终端尺寸 TTL 缓存 — 框架侧默认实现（零应用依赖）。

    接口与 ``src/tui/_screen.TerminalWidthCache`` 一致（duck typing），因此
    生产装配可直接注入后者（它多了内核服务单例与 SIGWINCH 联动），测试/独立
    ``render()`` 会话用本实现即可——框架不再 import 应用终端模块。

    语义：
      - TTL 内返回缓存值；过期后重新探测（``shutil.get_terminal_size``）；
      - ``set_dimensions`` 置覆盖标志：覆盖期间 TTL 到期不重新探测
        （``render(width=..., height=...)`` 语义：本会话尺寸固定）；
      - ``poll(max_age)`` 陈旧超阈值时主动重探，返回是否发生变化。
    """

    _instance: "TerminalSizeCache | None" = None
    _instance_lock = threading.Lock()

    def __init__(self, ttl: float = 60.0) -> None:
        self._ttl = ttl
        self._width = 0
        self._height = 0
        self._last_fetch = 0.0
        self._override = False
        self._lock = threading.Lock()
        self._fetch()

    # ── 尺寸探测 ─────────────────────────────────────
    @staticmethod
    def _read_size() -> tuple[int, int]:
        try:
            size = shutil.get_terminal_size(fallback=(80, 24))
            if size.columns > 0 and size.lines > 0:
                return (size.columns, size.lines)
        except (OSError, ValueError):
            _logger.debug("get_terminal_size 失败，回退 (80, 24)", exc_info=True)
        return (80, 24)

    def _fetch(self) -> None:
        with self._lock:
            if self._override:
                self._last_fetch = time.monotonic()
                return
            width, height = self._read_size()
            self._width = width
            self._height = height
            self._last_fetch = time.monotonic()

    # ── 公共接口（与 TerminalWidthCache 对齐）──────────
    def set_dimensions(self, width: int | None = None, height: int | None = None) -> None:
        """显式覆盖尺寸（覆盖期间 TTL 到期不重新探测）。"""
        with self._lock:
            if width is not None:
                self._width = max(0, int(width))
            if height is not None:
                self._height = max(0, int(height))
            self._override = True
            self._last_fetch = time.monotonic()

    def clear_override(self) -> None:
        """解除尺寸覆盖（恢复 TTL 探测）。"""
        with self._lock:
            self._override = False
            self._last_fetch = 0.0

    def get_width(self) -> int:
        """终端宽度（TTL 缓存）。"""
        self._maybe_refresh()
        with self._lock:
            return self._width

    def get_height(self) -> int:
        """终端高度（TTL 缓存）。"""
        self._maybe_refresh()
        with self._lock:
            return self._height

    def get_dimensions(self) -> tuple[int, int]:
        """终端尺寸 (宽度, 高度)。"""
        return (self.get_width(), self.get_height())

    def refresh_height(self) -> int:
        """强制刷新（宽高同时刷新）后返回高度。"""
        self._fetch()
        with self._lock:
            return self._height

    def force_refresh(self) -> None:
        """绕过 TTL 立即刷新。"""
        self._fetch()

    def clear(self) -> None:
        """清空缓存（下次查询强制刷新）。"""
        with self._lock:
            self._last_fetch = 0.0

    def poll(self, max_age: float) -> bool:
        """陈旧超过 ``max_age`` 秒时重探；返回尺寸是否变化。"""
        if self._override:
            return False
        with self._lock:
            if max_age > 0 and (time.monotonic() - self._last_fetch) <= max_age:
                return False
            old = (self._width, self._height)
        self._fetch()
        with self._lock:
            return (self._width, self._height) != old

    def _maybe_refresh(self) -> None:
        with self._lock:
            expired = (time.monotonic() - self._last_fetch) > self._ttl
        if expired:
            self._fetch()

    @classmethod
    def get_default(cls) -> "TerminalSizeCache":
        """进程级默认实例（双检锁）。"""
        if cls._instance is None:
            with cls._instance_lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance


__all__ = [
    "MODES",
    "CURSOR_SHAPES",
    "TerminalModeManager",
    "RawModeController",
    "TerminalSizeCache",
    "hyperlink",
    "linkify_runs",
    "linkify_text",
    "attach_links",
    "window_title_sequence",
    "cursor_shape_sequence",
    "strip_sequences",
    "capability_report",
]
