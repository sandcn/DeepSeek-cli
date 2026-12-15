"""theme_view — ThemeView 主题选择器视图（模态全屏视图，2026-10）。

``/theme`` 命令打开：App 在 ``model.fullscreen == "theme"`` 时经全屏视图注册
表**整屏只渲染本组件**，关闭后恢复完整聊天界面。

布局（React Ink 左右布局）：
  - 左栏「主题列表」：主题名 + 描述 + 当前标记（✓）；
  - 右栏「色板预览」：选中主题的语义色槽色块（accent/text/sep/…）——**实时
    预览**：↑↓ 移动即把该主题写入进程内配置并失效调色板缓存，全局即时
    生效；只有 Enter 确认时才持久化到 RC（Esc / 超时只回滚内存预览）。

键盘：
  - ↑↓/jk 选择（即时预览）· Enter 确认并关闭 · Esc 恢复打开时主题并关闭 ·
    g/G 首末 · / 搜索 · f 过滤 · n/N/p 匹配定位 · PgUp/PgDn 滚动 ·
    ? 帮助。
  - **编辑主题**（``e``）：编辑选中主题的配色槽位——↑↓/jk 选槽位 ·
    Enter 改色（输入 0-255 色号或 ``#rrggbb``，实时预览）· ``s`` 保存到
    RC ``custom_themes``（同名主题覆盖内置/扩展实现）· ``r``/``R`` 重置
    当前槽位/全部槽位 · ``Esc`` 退出编辑（放弃未保存修改）。颜色输入中
    Enter 确认 · Esc 取消 · 支持光标编辑（←/→/Home/End/Delete/Ctrl+A/E/U）。
  - **新建主题**（``a``）：以当前选中主题为模板新建——输入主题名（Enter
    创建 · Esc 取消；名字不能为空 / 含空白 / 过长 / 与已有主题重名）→
    创建草稿（运行时注册并即时预览，不落盘）并进入编辑模式；编辑配色后
    ``s`` 保存到 RC ``custom_themes``，成为列表中的自定义主题；``Esc``
    取消草稿（撤销临时注册、移除条目并恢复模板主题）。

数据源：命令线程构建 ``model.theme_view.entries``（``ThemeRegistry`` 主题集 +
当前主题）；主题应用经 ``update_config`` + 调色板缓存失效（与 config_view
编辑 theme 同路径）；编辑保存经 ``save_custom_theme`` 写 RC 并注册运行时
调色板（实时预览走内存预览，不落盘）。
"""

from __future__ import annotations

from src._ansi_text import sanitize_paste
from src.tui._width import truncate_width, wcswidth_simple
from src.tui.core.style import Style
from src.tui.ink import TEXT, Column, Row, StyledRun, h, use_input
from src.tui.ink.helpers import truncate_runs
from src.tui.ink.hooks import use_memo, usePaste
from src.tui.ink.widgets.listview import ListView

from ._modal_view import empty_modal_frame, is_modal_close_key, use_modal_scope
from ._view_common import (
    SEARCH_QUERY_MAX,
    build_header_runs,
    char_of,
    handle_search_input,
    jump_match,
    memo_key,
    pane_divider,
    run_search,
    split_panes,
    status_runs,
    viewport_rows,
)

__all__ = [
    "ThemeView",
    "_palette_preview_rows",
    "_edit_rows",
    "apply_theme",
    "save_theme_spec",
    "discard_theme_edit",
    "_validate_new_theme_name",
    "_search_prompt",
]

#: 颜色输入缓冲上限（``#rrggbb`` 7 字符，留出编辑余量）。
_COLOR_INPUT_MAX = 16
#: 新主题名长度上限。
_THEME_NAME_MAX = 32

#: 帮助面板键字符集（半角 ``?`` + 全角 ``？``）——中文输入法下按 ``?`` 常得到
#: 全角问号（U+FF1F）。
_HELP_CHARS = ("?", "\uff1f")

# ── 兜底样式（活动 palette 不可用时的安全侧；正常路径见 _view_styles） ──
_S_TITLE = Style(fg=45, bold=True)
_S_HINT = Style(fg=242)
_S_SEP = Style(fg=238)
_S_NAME = Style(fg=252)
_S_DESC = Style(fg=110)
_S_OK = Style(fg=40, bold=True)
_S_SEL_BG = Style(bg=237)
_S_SEL_MARK = Style(fg=45, bold=True)
_S_MATCH_BG = Style(bg=236)
_S_MATCH_CUR_BG = Style(bg=25)
_S_STATUS = Style(fg=221)
_S_WARN = Style(fg=214, bold=True)
_S_PROMPT = Style(fg=45, bold=True)
_S_SLOT = Style(fg=75)

_FALLBACK_STYLES = {
    "title": _S_TITLE,
    "hint": _S_HINT,
    "sep": _S_SEP,
    "name": _S_NAME,
    "desc": _S_DESC,
    "ok": _S_OK,
    "sel_bg": _S_SEL_BG,
    "sel_mark": _S_SEL_MARK,
    "match_bg": _S_MATCH_BG,
    "match_cur_bg": _S_MATCH_CUR_BG,
    "status": _S_STATUS,
    "warn": _S_WARN,
    "prompt": _S_PROMPT,
    "slot": _S_SLOT,
}


def _view_styles() -> dict:
    """当前活动 palette 派生的视图样式（浅色/深色主题下均可读）。

    2026-10 修复：主题选择器此前使用固定 256 色（``fg=252`` / ``bg=237``
    等），切到 light 主题或浅色终端背景后未选中行接近白字浅底，可读性
    明显下降。主题选择器自身的 chrome 也应跟随活动 palette；取不到
    palette 时回退到原静态样式，保持极端环境可用。
    """
    try:
        from src.tui.core._theme import get_active_palette

        palette = get_active_palette()
    except Exception:
        return dict(_FALLBACK_STYLES)
    return {
        "title": palette.accent_bold,
        "hint": palette.dim,
        "sep": palette.sep,
        "name": palette.text,
        "desc": palette.dim,
        "ok": palette.tool_ok,
        "sel_bg": palette.selection_bg,
        "sel_mark": palette.accent_bold,
        # 匹配行用 inverse（终端默认前后景自动适配），当前匹配用选择背景。
        "match_bg": Style(inverse=True),
        "match_cur_bg": palette.selection_bg,
        "status": palette.token,
        "warn": palette.tool_fail,
        "prompt": palette.accent_bold,
        "slot": palette.time,
    }


_KEYMAP = [
    {"group": "浏览", "keys": "↑↓/jk", "desc": "选择主题（即时预览）"},
    {"group": "浏览", "keys": "g/G", "desc": "首/末主题"},
    {"group": "浏览", "keys": "PgUp/PgDn", "desc": "滚动右栏/帮助"},
    {"group": "操作", "keys": "Enter", "desc": "浏览：确认并关闭 / 编辑：修改槽位颜色"},
    {"group": "操作", "keys": "Esc", "desc": "关闭帮助；编辑中退出编辑；列表中恢复原主题并关闭"},
    {"group": "编辑", "keys": "e", "desc": "编辑选中主题的配色"},
    {"group": "编辑", "keys": "a", "desc": "新建主题（以选中主题为模板）"},
    {"group": "编辑", "keys": "s", "desc": "保存主题颜色修改（新主题保存为自定义主题）"},
    {"group": "编辑", "keys": "r / R", "desc": "重置当前槽位 / 全部槽位"},
    {"group": "搜索", "keys": "/", "desc": "搜索主题"},
    {"group": "搜索", "keys": "f", "desc": "切换过滤"},
    {"group": "搜索", "keys": "n/N/p", "desc": "下一/上一匹配"},
    {"group": "通用", "keys": "?", "desc": "帮助面板"},
]


def _theme_names() -> tuple[str, ...]:
    """当前注册表主题名（导入/读取异常返回空元组，调用方按安全侧处理）。"""
    try:
        from src.tui.core._theme import ThemeRegistry

        return tuple(ThemeRegistry.names())
    except Exception:
        return ()


def _custom_theme_names() -> tuple[str, ...]:
    """RC ``custom_themes`` 中已保存的自定义主题名（读失败返回空元组）。"""
    try:
        from src.config.loader import get_rc

        rc = get_rc()
        custom = rc.get("custom_themes") if isinstance(rc, dict) else None
        if isinstance(custom, dict):
            return tuple(str(name) for name in custom)
    except Exception:
        pass
    return ()


def _validate_new_theme_name(raw, entries=()) -> tuple[str, str]:
    """新主题名校验 → ``(name, error)``（error 为空表示合法）。

    规则：去首尾空白后非空、不含空白/控制字符、长度 ≤ ``_THEME_NAME_MAX``、
    不与现有主题（注册表 / 列表条目 / RC 已存自定义主题）重名。
    """
    text = str(raw or "").strip()
    if not text:
        return "", "主题名不能为空"
    if any(ch.isspace() for ch in text):
        return "", "主题名不能包含空白字符"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return "", "主题名不能包含控制字符"
    if len(text) > _THEME_NAME_MAX:
        return "", f"主题名过长（最多 {_THEME_NAME_MAX} 个字符）"
    existing = set(_theme_names()) | set(_custom_theme_names())
    for entry in entries or ():
        if isinstance(entry, dict) and entry.get("name"):
            existing.add(str(entry.get("name")))
    if text in existing:
        return "", f"主题已存在：{text}"
    return text, ""


def apply_theme(
    name: str, *, persist: bool = True, allow_unregistered: bool = False,
) -> bool:
    """应用主题：更新配置 + 失效调色板缓存（与 config_view 编辑 theme 同路径）。

    Args:
        persist: False 时只更新进程内配置（导航即时预览，避免每次按键写盘）；
            Enter 确认 / 命令切换时传 True 持久化到 RC。
        allow_unregistered: 允许写回注册表之外的名称。仅用于 **Esc / 超时恢复
            打开前主题**：配置里原本就是已禁用/已移除主题时，必须把内存值
            还原成该名称，才能让 palette 回退到打开前状态；普通切换/预览
            仍拒绝未注册主题。

    Returns:
        True — 配置更新成功（persist 时为持久化成功）；
        False — 主题名为空/未注册，或配置持久化失败。
    """
    if not name:
        return False
    names = _theme_names()
    if names and name not in names and not allow_unregistered:
        return False
    try:
        from src.config.loader import update_config

        written = update_config("theme", name, persist=persist)
        # 2026-10：update_config 现在返回 bool；写失败（只读 RC / 磁盘满）
        # 不能再被当成成功，否则视图会显示“已应用”但重启后丢失。
        if written is False:
            return False
    except Exception:
        # 预览 / 持久化都直接报错：config.set 兜底会再次走 update_config，
        # 既可能重复写盘，也会把写入失败（返回 False）误当成成功。
        return False
    try:
        from src.tui.core._theme import _invalidate_palette_cache

        _invalidate_palette_cache()
    except Exception:
        import logging

        logging.getLogger(__name__).debug("忽略异常（best-effort 路径）", exc_info=True)
    return True


def _copy_spec(spec) -> dict:
    """槽位规格深拷贝（仅拷贝一层 dict，值为标量/字符串）。"""
    if not isinstance(spec, dict):
        return {}
    return {
        slot: (dict(style) if isinstance(style, dict) else style)
        for slot, style in spec.items()
    }


def _theme_spec(name: str) -> dict:
    """主题名 → 当前生效的完整槽位规格（异常/空名回退空 dict）。"""
    if not name:
        return {}
    try:
        from src.tui.core._theme import ThemeRegistry, palette_to_spec

        return palette_to_spec(ThemeRegistry.resolve(name))
    except Exception:
        return {}


def _preview_theme_spec(name: str, spec: dict) -> bool:
    """编辑中的规格 → 内存预览（实时生效，不落盘）。"""
    if not name or not isinstance(spec, dict):
        return False
    try:
        from src.tui.core._theme import palette_from_spec, preview_theme

        preview_theme(name, palette_from_spec(spec))
        return True
    except Exception:
        return False


def _clear_theme_preview(name: str) -> None:
    if not name:
        return
    try:
        from src.tui.core._theme import clear_theme_preview

        clear_theme_preview(name)
    except Exception:
        pass


def save_theme_spec(name: str, spec: dict) -> bool:
    """保存编辑后的主题（写 RC ``custom_themes`` + 注册运行时调色板）。"""
    try:
        from src.tui.core._theme import save_custom_theme

        return bool(save_custom_theme(name, spec, persist=True))
    except Exception:
        return False


def discard_theme_edit(state) -> None:
    """清除编辑预览并复位编辑态字段（退出编辑 / 超时清理共用）。

    新建主题草稿（``edit_is_new``）尚未保存：同时撤销其运行时注册并失效
    调色板缓存，避免草稿主题残留在注册表里。
    """
    if state is None:
        return
    theme_name = str(getattr(state, "edit_theme", "") or "")
    is_new = bool(getattr(state, "edit_is_new", False))
    if theme_name:
        _clear_theme_preview(theme_name)
        if is_new:
            try:
                from src.tui.core._theme import (
                    _invalidate_palette_cache,
                    unregister_theme,
                )

                unregister_theme(theme_name)
                _invalidate_palette_cache()
            except Exception:
                pass
    try:
        state.edit_mode = False
        state.edit_theme = ""
        state.edit_slot = 0
        state.edit_scroll = 0
        state.edit_spec = {}
        state.edit_original_spec = {}
        state.edit_input_mode = False
        state.edit_value = ""
        state.edit_cursor = 0
        state.edit_is_new = False
        state.edit_return_index = 0
        state.edit_return_theme = ""
        state.new_name_mode = False
        state.new_name_value = ""
        state.new_name_cursor = 0
    except Exception:
        pass


def _edit_slot_index(tv) -> int:
    """编辑模式当前槽位下标（钳制到合法范围）。"""
    from src.tui.core._theme import _PALETTE_SLOTS

    raw = getattr(tv, "edit_slot", 0) if tv is not None else 0
    return _clamp_int(raw, 0, len(_PALETTE_SLOTS) - 1)


def _set_slot_color(style_spec, color) -> dict:
    """在槽位样式规格上设置主色（沿用 fg / bg 通道与字型开关）。"""
    from src.tui.core._theme import color_to_spec

    out = dict(style_spec) if isinstance(style_spec, dict) else {}
    channel = "bg" if ("bg" in out and "fg" not in out) else "fg"
    encoded = color_to_spec(color)
    if encoded is not None:
        out[channel] = encoded
    return out


def _edit_rows(
    theme_name: str, spec: dict, original_spec: dict,
    slot_index: int, right_w: int, styles: dict | None = None,
    *, is_new: bool = False,
) -> list:
    """编辑模式右栏：槽位列表（选中标记 + 槽位 + 通道 + 色块 + 颜色 + 修改标记）。"""
    from src.tui.core._theme import _PALETTE_SLOTS, format_color, palette_from_spec

    st = styles or _view_styles()
    try:
        palette = palette_from_spec(spec)
    except Exception:
        palette = None
    data = spec if isinstance(spec, dict) else {}
    orig = original_spec if isinstance(original_spec, dict) else {}
    title = f"新建主题：{theme_name}（未保存）" if is_new else f"编辑主题：{theme_name}"
    rows: list = [
        [StyledRun(title, st["title"])],
        [StyledRun("\u2500" * max(1, right_w - 1), st["sep"])],
    ]
    for i, slot in enumerate(_PALETTE_SLOTS):
        style_spec = data.get(slot) if isinstance(data.get(slot), dict) else {}
        style = getattr(palette, slot, None) if palette is not None else None
        color = _slot_color(style) if style is not None else None
        bar_style = Style(fg=color) if color is not None else Style(fg=238)
        channel = "bg" if ("bg" in style_spec and "fg" not in style_spec) else "fg"
        modified = (data.get(slot) or {}) != (orig.get(slot) or {})
        runs = [
            StyledRun("\u25b6 " if i == slot_index else "  ",
                      st["sel_mark"] if i == slot_index else None),
            StyledRun(f"{slot:<16}", st["slot"]),
            StyledRun(f"{channel:<2} ", st["hint"]),
            StyledRun("\u2588" * 8, bar_style),
            StyledRun("  " + format_color(color), st["name"]),
        ]
        if modified:
            runs.append(StyledRun(" *", st["warn"]))
        if right_w > 0:
            runs = truncate_runs(runs, right_w)
        if i == slot_index:
            bg = st["sel_bg"]
            runs = [StyledRun(r.text, (r.style or Style()).merge(bg)) for r in runs]
        rows.append(runs)
    return rows


def _edit_slot_scroll(tv, vh: int, slot_index: int | None = None) -> None:
    """保证编辑模式选中槽位在可视窗口内（更新 ``edit_scroll``）。"""
    from src.tui.core._theme import _PALETTE_SLOTS

    if tv is None:
        return
    total = 2 + len(_PALETTE_SLOTS)
    visible = max(1, vh)
    limit = max(0, total - visible)
    scroll = _clamp_int(getattr(tv, "edit_scroll", 0), 0, limit)
    slot = _edit_slot_index(tv) if slot_index is None else _clamp_int(
        slot_index, 0, len(_PALETTE_SLOTS) - 1,
    )
    row = 2 + slot
    if row < scroll:
        scroll = row
    elif row >= scroll + visible:
        scroll = row - visible + 1
    tv.edit_scroll = _clamp_int(scroll, 0, limit)


def _move_edit_slot(tv, delta: int, vh: int) -> None:
    from src.tui.core._theme import _PALETTE_SLOTS

    if tv is None:
        return
    slot = _clamp_int(_edit_slot_index(tv) + delta, 0, len(_PALETTE_SLOTS) - 1)
    tv.edit_slot = slot
    _edit_slot_scroll(tv, vh, slot)


def _set_edit_slot(tv, slot: int, vh: int) -> None:
    from src.tui.core._theme import _PALETTE_SLOTS

    if tv is None:
        return
    tv.edit_slot = _clamp_int(slot, 0, len(_PALETTE_SLOTS) - 1)
    _edit_slot_scroll(tv, vh, tv.edit_slot)


def _edit_text_event(event, value: str, cursor: int, max_len: int) -> tuple[str, int, str]:
    """单行文本输入通用按键处理（颜色输入 / 新主题名输入共用）。

    Returns:
        ``(value, cursor, action)``——action 为 ``"edit"``（继续输入）、
        ``"confirm"``（Enter 提交）或 ``"cancel"``（Esc 取消）。
    """
    kind = getattr(event, "kind", "")
    ch = getattr(event, "char", "") or ""
    if kind == "escape" or (kind == "ctrl_key" and ch == "\x1b"):
        return value, cursor, "cancel"
    cur = _clamp_int(cursor, 0, len(value))
    if kind == "ctrl_key":
        if ch == "\x15":  # Ctrl+U
            return "", 0, "edit"
        if ch == "\x01":  # Ctrl+A
            return value, 0, "edit"
        if ch == "\x05":  # Ctrl+E
            return value, len(value), "edit"
        return value, cur, "edit"
    if kind == "enter":
        return value, cur, "confirm"
    if kind == "char":
        if ch and "\n" not in ch and "\r" not in ch and len(value) < max_len:
            return value[:cur] + ch + value[cur:], cur + 1, "edit"
        return value, cur, "edit"
    if kind == "backspace":
        if cur > 0:
            return value[:cur - 1] + value[cur:], cur - 1, "edit"
        return value, cur, "edit"
    if kind == "delete":
        # InputParser 将 Ctrl+U(2)/Ctrl+K(3)/Ctrl+W(1) 统一解析为 delete + modifier。
        modifier = getattr(event, "modifier", 0) or 0
        if modifier == 2:  # Ctrl+U：删至行首
            return value[cur:], 0, "edit"
        if modifier == 3:  # Ctrl+K：删至行尾
            return value[:cur], cur, "edit"
        if modifier == 1:  # Ctrl+W：删前一词
            head = value[:cur].rstrip()
            cut = head.rfind(" ") + 1
            return head[:cut] + value[cur:], cut, "edit"
        if cur < len(value):
            return value[:cur] + value[cur + 1:], cur, "edit"
        return value, cur, "edit"
    if kind == "arrow_left":
        return value, max(0, cur - 1), "edit"
    if kind == "arrow_right":
        return value, min(len(value), cur + 1), "edit"
    if kind == "home":
        return value, 0, "edit"
    if kind == "end":
        return value, len(value), "edit"
    return value, cur, "edit"


def _handle_color_input(event, tv) -> bool:
    """颜色输入模式按键处理（字符/退格/光标/Enter 确认/Esc 取消）。"""
    from src.tui.core._theme import _PALETTE_SLOTS, format_color, parse_color_text

    value = str(getattr(tv, "edit_value", "") or "")
    cursor = getattr(tv, "edit_cursor", 0)
    value, cursor, action = _edit_text_event(event, value, cursor, _COLOR_INPUT_MAX)
    if action == "cancel":
        tv.edit_input_mode = False
        tv.edit_value = ""
        tv.edit_cursor = 0
        tv.status_message = "已取消改色"
        return True
    if action == "confirm":
        slot = _PALETTE_SLOTS[_edit_slot_index(tv)]
        color = parse_color_text(value)
        if color is None:
            tv.edit_value = value
            tv.edit_cursor = cursor
            tv.status_message = f"颜色无效：{value or '(空)'}（需 0-255 或 #rrggbb）"
            return True
        spec = _copy_spec(getattr(tv, "edit_spec", {}) or {})
        style_spec = spec.get(slot) if isinstance(spec.get(slot), dict) else {}
        spec[slot] = _set_slot_color(style_spec, color)
        tv.edit_spec = spec
        _preview_theme_spec(str(getattr(tv, "edit_theme", "") or ""), spec)
        tv.edit_input_mode = False
        tv.edit_value = ""
        tv.edit_cursor = 0
        tv.status_message = f"已修改 {slot} = {format_color(color)}（按 s 保存）"
        return True
    tv.edit_value = value
    tv.edit_cursor = cursor
    return True


def _handle_new_name_input(event, tv, create) -> bool:
    """新主题名输入模式按键处理（Enter 调 ``create()`` 校验并创建草稿）。"""
    value = str(getattr(tv, "new_name_value", "") or "")
    cursor = getattr(tv, "new_name_cursor", 0)
    value, cursor, action = _edit_text_event(event, value, cursor, _THEME_NAME_MAX)
    if action == "cancel":
        tv.new_name_mode = False
        tv.new_name_value = ""
        tv.new_name_cursor = 0
        tv.status_message = "已取消新建主题"
        return True
    tv.new_name_value = value
    tv.new_name_cursor = cursor
    if action == "confirm":
        create()
    return True


def _handle_theme_paste(tv, visible: bool, text: str) -> bool:
    """输入模式粘贴（颜色输入 / 新主题名输入共用）：单行化、按上限截断、光标插入。"""
    if not visible or tv is None:
        return False
    if bool(getattr(tv, "edit_input_mode", False)):
        field, cursor_field, max_len = "edit_value", "edit_cursor", _COLOR_INPUT_MAX
    elif bool(getattr(tv, "new_name_mode", False)):
        field, cursor_field, max_len = (
            "new_name_value", "new_name_cursor", _THEME_NAME_MAX,
        )
    else:
        return False
    paste = sanitize_paste(text, multiline=False)
    if not paste:
        return True
    value = str(getattr(tv, field, "") or "")
    remaining = max_len - len(value)
    if remaining > 0:
        cur = max(0, min(len(value), _clamp_int(
            getattr(tv, cursor_field, len(value)), 0, len(value),
        )))
        insert = paste[:remaining]
        setattr(tv, field, value[:cur] + insert + value[cur:])
        setattr(tv, cursor_field, cur + len(insert))
    return True


def _valid_color(value):
    """Style.fg/bg 支持的合法颜色值（int 0-255 或 TrueColor），否则 None。"""
    from src.tui.core.color import TrueColor

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= 255 else None
    if isinstance(value, TrueColor):
        return value
    return None


def _slot_color(style):
    """从调色板槽位 ``Style`` 取主色（fg 优先，fg 为空时回退 bg）。

    ``code_bg`` / ``selection_bg`` 等槽位只有背景色；修复前只读 fg 会把它们
    显示成 ``-``，用户无法预览代码背景/选中背景。
    """
    for attr in ("fg", "bg"):
        color = _valid_color(getattr(style, attr, None))
        if color is not None:
            return color
    return None


def _palette_preview_rows(name: str, right_w: int, styles: dict | None = None) -> list:
    """选中主题 → 色板预览行（每个语义槽一行：名称 + 色块）。"""
    from src.tui.core._theme import ThemeRegistry, _PALETTE_SLOTS, format_color

    st = styles or _view_styles()
    rows: list = []
    try:
        palette = ThemeRegistry.resolve(name)
    except Exception:
        # 插件提供的主题工厂异常时只让该主题的色块显示为“-”，不能让整个
        # 主题选择器渲染崩溃。
        palette = None
    rows.append([StyledRun(str(name), st["title"])])
    rows.append([StyledRun("\u2500" * max(1, right_w - 1), st["sep"])])
    for slot in _PALETTE_SLOTS:
        style = getattr(palette, slot, None) if palette is not None else None
        color = _slot_color(style) if style is not None else None
        # █ 是实心块字符，终端用**前景色**绘制；只设 bg 会被实心块完全
        # 覆盖（所有色块显示成默认前景色，通常是白色）。色块必须设 fg。
        bar_style = Style(fg=color) if color is not None else Style(fg=238)
        rows.append([
            StyledRun(f"{slot:<16}", st["slot"]),
            StyledRun("  ", None),
            StyledRun("\u2588" * 8, bar_style),
            StyledRun("   " + format_color(color), st["hint"]),
        ])
    wrapped: list = []
    for row in rows:
        if right_w > 0:
            wrapped.append(truncate_runs(row, right_w))
        else:
            wrapped.append(row)
    return wrapped


def _search_prompt(query: str, width: int) -> str:
    """搜索输入行（``/查询▏``）：超宽时保留尾部并用省略号提示。

    修复前直接渲染 ``f"/{q}▏"``，粘贴长查询（上限 200 字符）会超出终端宽度
    造成自动换行/布局漂移；这里按显示宽度裁剪并保留光标。
    """
    text = f"/{query}\u258f"
    if width <= 0 or wcswidth_simple(text) <= width:
        return text
    if width <= 2:
        return "/\u2026"[:width]
    # 预留 "/" 与光标列；被裁剪时再加一个省略号列。
    budget = max(0, width - 3)
    rev: list[str] = []
    used = 0
    for ch in reversed(str(query)):
        cw = wcswidth_simple(ch)
        if used + cw > budget:
            break
        rev.append(ch)
        used += cw
    tail = "".join(reversed(rev))
    return f"/\u2026{tail}\u258f"


def _clamp_int(value, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        number = low
    return max(low, min(number, high))


def _selected_index(tv, entries: list) -> int:
    """当前选择项在**完整 entries** 中的下标（统一坐标）。"""
    if not entries:
        return 0
    return _clamp_int(getattr(tv, "selected", 0) or 0, 0, len(entries) - 1)


def _filter_index_map(tv, entries: list) -> list[int]:
    """过滤后的「完整 entries 下标」列表（无有效过滤时返回全量）。"""
    total = len(entries)
    if not total:
        return []
    matches = [i for i in (getattr(tv, "search_matches", None) or [])
               if isinstance(i, int) and 0 <= i < total]
    search_filter = bool(getattr(tv, "search_filter", False))
    search_pattern = str(getattr(tv, "search_pattern", "") or "")
    if search_filter and search_pattern and matches:
        allowed = set(matches)
        return [i for i in range(total) if i in allowed]
    return list(range(total))


def _entry_name(entries: list, index: int) -> str:
    if not entries:
        return ""
    entry = entries[_clamp_int(index, 0, len(entries) - 1)]
    return str(entry.get("name", "")) if isinstance(entry, dict) else ""


def ThemeView(props) -> object:
    """主题选择器视图组件（模态全屏视图）。"""
    model = props["model"]
    width = props.get("width", 0) or 0
    tv = getattr(model, "theme_view", None)
    visible = bool(tv is not None and tv.visible and not tv.done)
    entries = list(getattr(tv, "entries", None) or []) if tv is not None else []
    original = (getattr(tv, "original", "") or "") if tv is not None else ""
    help_open = bool(getattr(tv, "help_open", False)) if tv is not None else False
    search_mode = bool(getattr(tv, "search_mode", False)) if tv is not None else False
    pattern = (getattr(tv, "search_pattern", "") or "") if tv is not None else ""
    filter_on = bool(getattr(tv, "search_filter", False)) if tv is not None else False
    matches = list(getattr(tv, "search_matches", None) or []) if tv is not None else []
    status_message = (getattr(tv, "status_message", "") or "") if tv is not None else ""
    edit_mode = bool(getattr(tv, "edit_mode", False)) if tv is not None else False
    edit_theme = (getattr(tv, "edit_theme", "") or "") if tv is not None else ""
    edit_slot = _edit_slot_index(tv) if tv is not None else 0
    edit_spec = _copy_spec(getattr(tv, "edit_spec", {}) or {}) if tv is not None else {}
    edit_original_spec = (
        _copy_spec(getattr(tv, "edit_original_spec", {}) or {}) if tv is not None else {}
    )
    edit_input_mode = bool(getattr(tv, "edit_input_mode", False)) if tv is not None else False
    edit_value = (getattr(tv, "edit_value", "") or "") if tv is not None else ""
    edit_is_new = bool(getattr(tv, "edit_is_new", False)) if tv is not None else False
    new_name_mode = bool(getattr(tv, "new_name_mode", False)) if tv is not None else False
    new_name_value = (getattr(tv, "new_name_value", "") or "") if tv is not None else ""
    styles = _view_styles()

    # ── 选择坐标：selected 始终是完整 entries 下标；过滤只影响显示行 ──
    filter_active = bool(filter_on and pattern and matches)
    index_map = _filter_index_map(tv, entries) if tv is not None else list(range(len(entries)))
    items = [entries[i] for i in index_map]
    total = len(items)
    selected_index = _selected_index(tv, entries)
    if total:
        try:
            sel_row = index_map.index(selected_index)
        except ValueError:
            # 过滤后当前项不可见：显示首行；所有正常交互都会先同步选择。
            sel_row = 0
    else:
        sel_row = 0
    sel_name = _entry_name(entries, selected_index) if entries else original

    left_w, right_w = split_panes(width, fallback=(28, 40))
    extra_rows = (
        (1 if search_mode else 0)
        + (1 if status_message else 0)
        + (1 if edit_input_mode else 0)
        + (1 if new_name_mode else 0)
    )
    vh = max(4, viewport_rows() - extra_rows)

    # ── 内容行（**单一** use_memo：hook 调用必须无条件且数量恒定） ──
    def _content_rows() -> list:
        if help_open:
            from ._view_common import help_panel_rows

            return help_panel_rows(
                _KEYMAP, right_w, key_style=styles["warn"], group_style=styles["desc"],
                desc_style=styles["name"], sep_style=styles["sep"],
            )
        if edit_mode:
            return _edit_rows(
                edit_theme or sel_name, edit_spec, edit_original_spec,
                edit_slot, right_w, styles, is_new=edit_is_new,
            )
        return _palette_preview_rows(sel_name, right_w, styles)

    content_rows = use_memo(
        _content_rows,
        (
            help_open, sel_name, right_w, memo_key(styles),
            1 if edit_mode else 0, 1 if edit_is_new else 0, edit_theme, edit_slot,
            memo_key(edit_spec), memo_key(edit_original_spec),
        ),
    )
    if help_open:
        scroll_attr = "help_scroll"
    elif edit_mode:
        scroll_attr = "edit_scroll"
    else:
        scroll_attr = "scroll"
    scroll = _clamp_int(
        getattr(tv, scroll_attr, 0) if tv is not None else 0,
        0,
        max(0, len(content_rows) - vh),
    )
    if tv is not None and scroll != getattr(tv, scroll_attr, None):
        setattr(tv, scroll_attr, scroll)
    window = content_rows[scroll:scroll + max(1, vh)]

    # ── 当前搜索匹配（用于列表高亮） ──
    matched_set = set(matches) if (pattern and matches) else set()
    cur_match_entry = -1
    if matched_set and 0 <= getattr(tv, "search_idx", -1) < len(matches):
        cur_match_entry = matches[getattr(tv, "search_idx", -1)]

    def _row_entry(row) -> int | None:
        """当前渲染帧的 ListView 行号 → 完整 entries 下标。"""
        if not index_map:
            return None
        return index_map[_clamp_int(row, 0, len(index_map) - 1)]

    def _preview(index, *, persist: bool = False) -> bool:
        """应用一个**完整 entries 下标**对应的主题（默认仅内存即时预览）。"""
        if tv is None or not entries or index is None:
            return False
        index = _clamp_int(index, 0, len(entries) - 1)
        tv.selected = index
        name = _entry_name(entries, index)
        if not name:
            return False
        if not apply_theme(name, persist=persist):
            tv.status_message = f"应用失败：{name}"
            return False
        tv.status_message = f"预览：{name}"
        for e in entries:
            if isinstance(e, dict):
                e["active"] = (e.get("name") == name)
        return True

    def _scroll_by(delta: int) -> None:
        if tv is None:
            return
        if bool(getattr(tv, "help_open", False)):
            attr = "help_scroll"
            total = len(content_rows)
        elif bool(getattr(tv, "edit_mode", False)):
            from src.tui.core._theme import _PALETTE_SLOTS

            attr = "edit_scroll"
            total = 2 + len(_PALETTE_SLOTS)
        else:
            attr = "scroll"
            total = len(content_rows)
        limit = max(0, total - vh)
        cur = _clamp_int(getattr(tv, attr, 0), 0, limit)
        setattr(tv, attr, _clamp_int(cur + delta, 0, limit))

    def _on_jump(index: int) -> None:
        _preview(index)

    def _enter_edit(index: int) -> bool:
        """进入编辑模式：快照选中主题配色规格并实时预览。"""
        if tv is None or not entries:
            return False
        name = _entry_name(entries, index)
        if not name:
            return False
        if not _preview(index):
            return False
        spec = _theme_spec(name)
        if not spec:
            tv.status_message = f"无法读取主题配色：{name}"
            return False
        tv.edit_mode = True
        tv.edit_theme = name
        tv.edit_slot = 0
        tv.edit_scroll = 0
        tv.edit_spec = spec
        tv.edit_original_spec = _copy_spec(spec)
        tv.edit_input_mode = False
        tv.edit_value = ""
        tv.edit_cursor = 0
        tv.status_message = f"编辑主题：{name}（Enter 改色 · s 保存 · Esc 退出）"
        return True

    def _live_entries() -> list:
        """视图状态里的主题列表（可写；渲染快照 ``entries`` 只是复制）。"""
        live = getattr(tv, "entries", None)
        if not isinstance(live, list):
            live = []
            tv.entries = live
        return live

    def _start_new_theme() -> None:
        """校验新主题名 → 创建草稿（运行时注册 + 即时预览）并进入编辑模式。"""
        live = _live_entries()
        name, err = _validate_new_theme_name(
            getattr(tv, "new_name_value", ""), live,
        )
        if err:
            tv.status_message = err
            return
        return_index = _selected_index(tv, live)
        template = _entry_name(live, return_index) or "dark"
        spec = _theme_spec(template) or _theme_spec("dark")
        if not spec:
            tv.status_message = f"无法读取模板主题配色：{template}"
            return
        try:
            from src.tui.core._theme import palette_from_spec, register_theme

            palette = palette_from_spec(spec)
            register_theme(name, lambda p=palette: p)
        except Exception:
            tv.status_message = f"创建主题失败：{name}"
            return
        # 过滤/搜索状态可能隐藏新条目：新建后清空搜索状态，保证新条目可见。
        try:
            tv.reset_search()
        except Exception:
            pass
        live.append({"name": name, "desc": "自定义主题（未保存）", "active": False})
        tv.new_name_mode = False
        tv.new_name_value = ""
        tv.new_name_cursor = 0
        tv.selected = len(live) - 1
        tv.edit_mode = True
        tv.edit_theme = name
        tv.edit_is_new = True
        tv.edit_return_index = return_index
        tv.edit_return_theme = template
        tv.edit_slot = 0
        tv.edit_scroll = 0
        tv.edit_spec = _copy_spec(spec)
        tv.edit_original_spec = _copy_spec(spec)
        tv.edit_input_mode = False
        tv.edit_value = ""
        tv.edit_cursor = 0
        if not apply_theme(name, persist=False):
            tv.status_message = f"预览失败：{name}（可继续编辑后保存）"
            return
        for entry in live:
            if isinstance(entry, dict):
                entry["active"] = (entry.get("name") == name)
        tv.status_message = f"已创建新主题：{name}（Enter 改色 · s 保存 · Esc 取消）"

    def _cancel_edit() -> None:
        """退出编辑模式并放弃未保存修改（恢复注册表原配色）。"""
        name = str(getattr(tv, "edit_theme", "") or "")
        is_new = bool(getattr(tv, "edit_is_new", False))
        return_theme = str(getattr(tv, "edit_return_theme", "") or "")
        return_index = getattr(tv, "edit_return_index", 0)
        discard_theme_edit(tv)
        if is_new:
            # 新建草稿未保存：移除列表条目、恢复选中与模板主题预览。
            live = _live_entries()
            live[:] = [
                entry for entry in live
                if not (isinstance(entry, dict) and entry.get("name") == name)
            ]
            tv.selected = _clamp_int(return_index, 0, max(0, len(live) - 1))
            for entry in live:
                if isinstance(entry, dict):
                    entry["active"] = (entry.get("name") == return_theme)
            if return_theme:
                apply_theme(return_theme, persist=False, allow_unregistered=True)
            tv.status_message = f"已取消新主题：{name}"
            return
        tv.status_message = "已退出编辑"

    def _save_edit() -> None:
        """保存编辑中的槽位配色（写 RC custom_themes + 注册运行时主题）。"""
        name = str(getattr(tv, "edit_theme", "") or "")
        spec = _copy_spec(getattr(tv, "edit_spec", {}) or {})
        if not name or not spec:
            tv.status_message = "没有可保存的主题"
            return
        is_new = bool(getattr(tv, "edit_is_new", False))
        keep_theme = str(getattr(tv, "original", "") or "")
        # 保存主题定义时只写 custom_themes：先把内存活动主题切回打开时主题，
        # 避免整文件落盘顺带把预览主题写入 RC.theme；保存后再切回当前预览。
        switched = bool(keep_theme and keep_theme != name)
        if switched:
            apply_theme(keep_theme, persist=False, allow_unregistered=True)
        ok = save_theme_spec(name, spec)
        if switched:
            apply_theme(name, persist=False, allow_unregistered=True)
        if not ok:
            tv.status_message = f"保存失败：{name}（配置写入失败）"
            return
        tv.edit_original_spec = _copy_spec(spec)
        if is_new:
            tv.edit_is_new = False
            tv.edit_return_index = 0
            tv.edit_return_theme = ""
            for entry in _live_entries():
                if isinstance(entry, dict) and entry.get("name") == name:
                    entry["desc"] = f"{name}（自定义）"
            tv.status_message = f"已保存新主题：{name}（Enter 确认并关闭）"
        else:
            tv.status_message = f"已保存主题：{name}"

    def _reset_edit_slot(all_slots: bool) -> None:
        """重置当前槽位 / 全部槽位为进入编辑时的原始配色（预览即时生效）。"""
        from src.tui.core._theme import _PALETTE_SLOTS

        orig = _copy_spec(getattr(tv, "edit_original_spec", {}) or {})
        if not orig:
            tv.status_message = "没有可重置的原始配色"
            return
        if all_slots:
            tv.edit_spec = orig
            _preview_theme_spec(str(getattr(tv, "edit_theme", "") or ""), orig)
            tv.status_message = "已重置全部槽位（按 s 保存）"
            return
        slot = _PALETTE_SLOTS[_edit_slot_index(tv)]
        spec = _copy_spec(getattr(tv, "edit_spec", {}) or {})
        if slot in orig:
            value = orig[slot]
            spec[slot] = dict(value) if isinstance(value, dict) else value
        tv.edit_spec = spec
        _preview_theme_spec(str(getattr(tv, "edit_theme", "") or ""), spec)
        tv.status_message = f"已重置槽位：{slot}（按 s 保存）"

    def _start_color_input() -> None:
        """进入颜色输入模式（预填当前主色文本，光标置末尾）。"""
        from src.tui.core._theme import _PALETTE_SLOTS, format_color, style_from_spec

        slot = _PALETTE_SLOTS[_edit_slot_index(tv)]
        spec = getattr(tv, "edit_spec", {}) or {}
        style_spec = spec.get(slot) if isinstance(spec.get(slot), dict) else {}
        color = _slot_color(style_from_spec(style_spec))
        text = format_color(color) if color is not None else ""
        tv.edit_input_mode = True
        tv.edit_value = text
        tv.edit_cursor = len(text)
        tv.status_message = f"编辑 {slot}：输入 0-255 或 #rrggbb"

    def _handle(event) -> bool:
        if not visible or tv is None:
            return False

        # ── 新主题名输入模式（独占按键，必须先于一切模式） ──
        if bool(getattr(tv, "new_name_mode", False)):
            return _handle_new_name_input(event, tv, _start_new_theme)

        # ── 颜色输入模式（独占按键，必须先于一切模式） ──
        if bool(getattr(tv, "edit_input_mode", False)):
            return _handle_color_input(event, tv)

        ch = char_of(event)

        # ── 帮助面板是模态：除 ?/Esc 与翻页滚动外一律消费 ──
        if bool(getattr(tv, "help_open", False)):
            if is_modal_close_key(event) or (event.kind == "char" and ch in _HELP_CHARS):
                tv.help_open = False
                tv.cursor = 0
                tv.scroll = 0
                tv.help_scroll = 0
                return True
            if event.kind in ("page_up", "page_down"):
                _scroll_by((-1 if event.kind == "page_up" else 1) * max(1, vh - 1))
            return True

        # ── 编辑主题模式（槽位导航 / 改色 / 保存 / 重置 / 退出） ──
        if bool(getattr(tv, "edit_mode", False)):
            kind = getattr(event, "kind", "")
            if is_modal_close_key(event):
                _cancel_edit()
                return True
            if kind == "arrow_down" or (kind == "char" and ch == "j"):
                _move_edit_slot(tv, 1, vh)
                return True
            if kind == "arrow_up" or (kind == "char" and ch == "k"):
                _move_edit_slot(tv, -1, vh)
                return True
            if kind == "char" and ch == "g":
                _set_edit_slot(tv, 0, vh)
                return True
            if kind == "char" and ch == "G":
                from src.tui.core._theme import _PALETTE_SLOTS

                _set_edit_slot(tv, len(_PALETTE_SLOTS) - 1, vh)
                return True
            if kind == "enter":
                _start_color_input()
                return True
            if kind == "char" and ch in ("s", "S"):
                _save_edit()
                return True
            if kind == "char" and ch == "r":
                _reset_edit_slot(False)
                return True
            if kind == "char" and ch == "R":
                _reset_edit_slot(True)
                return True
            if kind == "char" and ch in _HELP_CHARS:
                tv.help_open = True
                tv.help_scroll = 0
                return True
            if kind in ("page_up", "page_down"):
                _scroll_by((-1 if kind == "page_up" else 1) * max(1, vh - 1))
                return True
            return True

        # ── 搜索输入模式 ──
        verdict = handle_search_input(event, tv, max_len=SEARCH_QUERY_MAX)
        if verdict == "cancel":
            tv.search_mode = False
            tv.search_query = ""
            return True
        if verdict == "run":
            was_filter = bool(tv.search_filter)
            before = _selected_index(tv, entries) if entries else 0
            first_ok = {"ok": True}

            def _on_first(index: int) -> None:
                first_ok["ok"] = _preview(index)

            run_search(
                tv, entries, getattr(tv, "search_query", "") or "",
                lambda e: f"{e.get('name', '')} {e.get('desc', '')}",
                on_first=_on_first, label="主题",
            )
            if tv.search_matches and not first_ok["ok"]:
                # 首匹配应用失败：回到搜索前选择，避免“界面选中新项但实际
                # 主题仍是旧项”的静默不一致；过滤态也一并关闭。
                if entries:
                    tv.selected = before
                tv.search_filter = False
                tv.status_message = (
                    f"应用失败：{_entry_name(entries, tv.search_matches[0])}"
                )
                return True
            # 无匹配时过滤态必须复位，否则列表显示全量但 search_filter 仍为
            # True，f 无法关闭，后续搜索又会“意外”重新过滤。
            if not tv.search_matches:
                tv.search_filter = False
                if was_filter:
                    tv.status_message = f"{tv.status_message} · 过滤已关闭"
            return True
        if verdict == "consume":
            # 搜索输入中 Ctrl+H 也应能退出输入模式（Esc 已由 cancel 处理）。
            if is_modal_close_key(event):
                tv.search_mode = False
                tv.search_query = ""
            return True

        if is_modal_close_key(event):
            current = _entry_name(entries, _selected_index(tv, entries)) if entries else ""
            if original and current and current != original:
                # 预览只改内存；Esc 恢复原主题同样无需再次落盘（磁盘仍是原值）。
                # 原主题可能已被 Profile/Patch 禁用（不在注册表）——恢复路径
                # 允许写回该名称，否则用户会被困在选择器里无法取消。
                if not apply_theme(
                    original, persist=False, allow_unregistered=True,
                ):
                    tv.status_message = f"恢复失败：{original}"
                    return True
                tv.status_message = f"已恢复：{original}"
            tv.try_set_final("cancel")
            return True

        # 右栏 / 帮助内容滚动（页面未超出一屏时把 PageUp/PageDown 放给列表）。
        if event.kind in ("page_up", "page_down"):
            if len(content_rows) > vh:
                _scroll_by((-1 if event.kind == "page_up" else 1) * max(1, vh - 1))
                return True
            return False

        if event.kind == "char":
            if ch in _HELP_CHARS:
                tv.help_open = not bool(tv.help_open)
                tv.cursor = 0
                tv.scroll = 0
                tv.help_scroll = 0
                return True
            if ch == "/":
                tv.search_mode = True
                tv.search_query = getattr(tv, "search_pattern", "") or ""
                return True
            if ch == "a":
                tv.new_name_mode = True
                tv.new_name_value = ""
                tv.new_name_cursor = 0
                tv.status_message = "输入新主题名（Enter 创建 · Esc 取消）"
                return True
            if ch == "e" and entries:
                _enter_edit(_selected_index(tv, entries))
                return True
            if ch in ("n", "N", "p") and bool(getattr(tv, "search_pattern", "")):
                jump_match(tv, 1 if ch == "n" else -1, on_jump=_on_jump)
                return True
            if ch == "f":
                live_matches = [
                    i for i in (getattr(tv, "search_matches", None) or [])
                    if isinstance(i, int) and 0 <= i < len(entries)
                ]
                if not live_matches:
                    if bool(tv.search_filter):
                        tv.search_filter = False
                        tv.status_message = "过滤已关闭（无匹配）"
                    else:
                        tv.status_message = "过滤需先搜索且有匹配"
                    return True
                if bool(tv.search_filter):
                    tv.search_filter = False
                    tv.status_message = "过滤关闭"
                    return True
                tv.search_filter = True
                selected_current = _selected_index(tv, entries)
                if selected_current not in live_matches:
                    applied = _preview(live_matches[0])
                    if not applied:
                        tv.selected = selected_current
                        tv.search_filter = False
                        tv.status_message = "过滤开启失败：应用主题失败"
                        return True
                tv.status_message = "过滤开启"
                return True

        if event.kind == "enter" and total:
            index = _selected_index(tv, entries)
            # Enter 是唯一持久化点：导航/搜索/过滤预览只改内存，避免每按一次
            # 方向键就整文件写 RC。
            if not _preview(index, persist=True):
                return True
            tv.status_message = f"已应用：{_entry_name(entries, index)}"
            tv.try_set_final("done")
            return True
        return False

    use_input(_handle, visible)
    usePaste(
        lambda text: _handle_theme_paste(tv, visible, text),
        {"isActive": bool(
            visible and tv is not None and (edit_input_mode or new_name_mode)
        )},
    )
    use_modal_scope(visible)

    if not visible:
        return empty_modal_frame()

    def _render_left(item, idx, is_sel):
        e = item if isinstance(item, dict) else {}
        orig_idx = int(e.get("_index", idx))
        active = bool(e.get("active"))
        runs = [
            StyledRun("\u25b6 " if is_sel else "  ", styles["sel_mark"] if is_sel else None),
            StyledRun(str(e.get("name", "")), styles["name"]),
        ]
        # ✓ 放在描述之前：描述较长时保留当前主题标记（修复前放在最后，
        # truncate_runs 会把 ✓ 整个裁掉）。
        if active:
            runs.append(StyledRun("  \u2713", styles["ok"]))
        runs.append(StyledRun("  " + str(e.get("desc", "")), styles["desc"]))
        if left_w > 0:
            runs = truncate_runs(runs, left_w)
        bg = None
        if is_sel:
            bg = styles["sel_bg"]
        elif orig_idx == cur_match_entry:
            bg = styles["match_cur_bg"]
        elif orig_idx in matched_set:
            bg = styles["match_bg"]
        if bg is not None:
            runs = [StyledRun(r.text, (r.style or Style()).merge(bg)) for r in runs]
        return h(TEXT, {"styled": runs, "height": 1, "key": f"tv-{idx}"})

    display_items = [{**e, "_index": index_map[idx]} for idx, e in enumerate(items)]

    ledger = h(ListView, {
        "items": display_items,
        "height": vh,
        "width": left_w,
        "cursor": sel_row if total else 0,
        "renderItem": _render_left,
        "onNavigate": lambda idx: _preview(_row_entry(idx)),
        "focus": visible and not search_mode and not help_open and not edit_mode,
    })

    right_children: list = []
    for i, runs in enumerate(window):
        right_children.append(h(TEXT, {
            "styled": runs, "height": 1, "key": f"tv-f-{i}",
        }))

    if new_name_mode:
        hint = "  输入新主题名 · Enter 创建 · Esc 取消"
    elif edit_input_mode:
        hint = "  输入颜色（0-255 或 #rrggbb）· Enter 确认 · Esc 取消"
    elif edit_mode:
        if edit_is_new:
            hint = "  ↑↓/jk 槽位 · Enter 改色 · s 保存新主题 · r/R 重置 · Esc 取消"
        else:
            hint = "  ↑↓/jk 槽位 · Enter 改色 · s 保存 · r/R 重置 · Esc 退出编辑"
    elif search_mode:
        hint = "  输入搜索词 · Enter 执行 · Esc 取消"
    elif help_open:
        hint = "  帮助面板 · ? / Esc 关闭"
    else:
        hint = "  ↑↓/jk 选择（即时预览）· Enter 确认 · e 编辑 · a 新建 · Esc 恢复原主题 · ? 帮助"
    segs = [f" · {len(entries)} 个主题"]
    if filter_active:
        segs.append(f" · 过滤 {total}")
    if edit_mode and edit_theme:
        segs.append(f" · 新建 {edit_theme}" if edit_is_new else f" · 编辑 {edit_theme}")
    if original:
        segs.append(f" · 原主题 {original}")
    header_runs = build_header_runs(
        "\u258d\U0001f3a8 主题选择器", styles["title"], segs, hint, width,
        hint_style=styles["hint"], sep_style=styles["sep"],
    )

    children: list = [
        h(TEXT, {"styled": header_runs, "height": 1, "key": "tv-header"}),
        h(Row, None, [
            ledger,
            pane_divider(max(vh, len(right_children)), styles["sep"]),
            h(Column, {"width": right_w}, right_children),
        ]),
    ]
    sruns = status_runs([], style=styles["status"], message=status_message,
                        message_style=styles["status"], width=width)
    if sruns:
        children.append(h(TEXT, {"styled": sruns, "height": 1, "key": "tv-status"}))
    if search_mode:
        q = getattr(tv, "search_query", "") or ""
        children.append(h(TEXT, {
            "children": _search_prompt(q, width), "style": styles["prompt"],
            "height": 1, "key": "tv-search",
        }))
    if edit_input_mode:
        from src.tui.core._theme import _PALETTE_SLOTS

        slot_name = _PALETTE_SLOTS[edit_slot] if 0 <= edit_slot < len(_PALETTE_SLOTS) else ""
        children.append(h(TEXT, {
            "children": f"颜色 {slot_name}: {edit_value}\u258f",
            "style": styles["prompt"], "height": 1, "key": "tv-edit-input",
        }))
    if new_name_mode:
        prompt = f"新主题名: {new_name_value}\u258f"
        if width > 0:
            prompt = truncate_width(prompt, width)
        children.append(h(TEXT, {
            "children": prompt, "style": styles["prompt"],
            "height": 1, "key": "tv-new-name",
        }))
    return h(Column, None, children)
