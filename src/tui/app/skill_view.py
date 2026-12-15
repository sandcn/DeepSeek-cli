"""skill_view — SkillView 技能浏览器视图（模态全屏视图，2026-10）。

``/skill`` 命令打开：App 在 ``model.fullscreen == "skill"`` 时经全屏视图注册
表**整屏只渲染本组件**，关闭后恢复完整聊天界面。视图浏览 / 管理技能
（``src.skills.default_registry``）。

布局（React Ink 左右布局）：
  - 左栏「技能列表」：技能名 + 来源标签 + 调用面标记（M/U）；
  - 右栏「详情」：选中技能全部字段 + 指令正文（按栏宽换行）；
  - 新增 / 编辑技能时切换为**整屏表单**（与 /models 表单同一范式）：
    字段列表（名称 / 描述 / 何时使用 / 模型可调用 / 用户可调用 / 正文）
    + 底部字段输入行 / 操作提示。

键盘：
  - 左栏：↑↓/jk 选择 · l/Enter 查看详情 · g/G 首末 · Esc/Ctrl+H 关闭；
  - 右栏：jk/↑↓ 滚动 · h 返回左栏；
  - 操作：``a`` 新增技能 · ``e`` 编辑选中技能 · ``i`` 安装（输入 owner/repo）·
    ``u`` 更新选中 · ``x`` 卸载选中（再按确认）· ``r`` 刷新列表；
  - 表单：↑↓/jk 选字段 · Enter 编辑文本字段 / 切换开关 / 打开外部编辑器编辑
    正文（``$EDITOR``，默认 vim）· ``s`` 保存（校验后写 SKILL.md）· Esc 取消；
    文本字段输入中 Enter 确认 · Esc 取消，支持光标编辑与 Ctrl+U/A/E；
  - 通用：``/`` 搜索 · ``n``/``N``/``p`` 定位匹配 · ``f`` 过滤 · ``?`` 帮助。

保存由视图经 ``src.skills.store`` 同步写入技能文件（校验失败 / 写盘失败保留
表单并显示错误），成功后递增 ``refresh_seq`` 由命令线程失效缓存并重建列表
（``focus_name`` 定位到刚保存的技能）。
"""

from __future__ import annotations

from src._ansi_text import sanitize_paste
from src.skills.store import (
    SkillStoreError,
    create_skill,
    update_skill,
    validate_skill_fields,
)
from src.tui._external_editor import run_external_editor
from src.tui._width import truncate_width, wcswidth_simple
from src.tui.core.style import Style
from src.tui.ink import TEXT, Column, Row, StyledRun, h, use_input
from src.tui.ink.helpers import truncate_runs, wrap_runs_by_width
from src.tui.ink.hooks import use_memo, usePaste
from src.tui.ink.widgets.listview import ListView

from ._inspector_pane import PaneState, handle_nav, resolve
from ._modal_view import empty_modal_frame, is_modal_close_key, use_modal_scope
from ._view_common import (
    SEARCH_QUERY_MAX,
    build_header_runs,
    char_of,
    clamp_index,
    handle_search_input,
    help_panel_rows,
    jump_match,
    memo_key,
    pad_to_width,
    pane_divider,
    run_search,
    split_panes,
    status_runs,
    text_input_event,
    viewport_rows,
)

__all__ = ["SkillView", "_skill_search_text", "_detail_rows"]

_S_TITLE = Style(fg=45, bold=True)
_S_HINT = Style(fg=242)
_S_SEP = Style(fg=238)
_S_NAME = Style(fg=252)
_S_TAG = Style(fg=110)
_S_FIELD = Style(fg=75)
_S_VALUE = Style(fg=252)
_S_BODY = Style(fg=252)
_S_OK = Style(fg=40, bold=True)
_S_WARN = Style(fg=214, bold=True)
_S_DIMTAG = Style(fg=238)
_S_SEL_BG = Style(bg=237)
_S_SEL_MARK = Style(fg=45, bold=True)
_S_INSP_BG = Style(bg=237)
_S_MATCH_BG = Style(bg=236)
_S_MATCH_CUR_BG = Style(bg=25)
_S_STATUS = Style(fg=221)
_S_PROMPT = Style(fg=45, bold=True)

_HELP_CHARS = ("?", "\uff1f")

_KEYMAP = [
    {"group": "浏览", "keys": "↑↓/jk", "desc": "选择技能"},
    {"group": "浏览", "keys": "l/Enter", "desc": "查看详情"},
    {"group": "浏览", "keys": "h", "desc": "返回列表"},
    {"group": "操作", "keys": "a", "desc": "新增技能（表单）"},
    {"group": "操作", "keys": "e", "desc": "编辑选中技能（表单）"},
    {"group": "操作", "keys": "i", "desc": "安装 owner/repo"},
    {"group": "操作", "keys": "u", "desc": "更新选中技能"},
    {"group": "操作", "keys": "x", "desc": "卸载选中（再按确认）"},
    {"group": "操作", "keys": "r", "desc": "刷新列表"},
    {"group": "编辑表单", "keys": "↑↓/jk", "desc": "选择字段"},
    {"group": "编辑表单", "keys": "Enter", "desc": "编辑字段 / 切换开关 / 打开编辑器（正文）"},
    {"group": "编辑表单", "keys": "s", "desc": "保存技能"},
    {"group": "编辑表单", "keys": "Esc", "desc": "取消编辑"},
    {"group": "搜索", "keys": "/", "desc": "搜索技能"},
    {"group": "搜索", "keys": "n/N/p", "desc": "下一/上一匹配"},
    {"group": "通用", "keys": "?", "desc": "帮助面板"},
    {"group": "通用", "keys": "Esc", "desc": "关闭视图"},
]

#: 技能编辑表单字段（key 对应 frontmatter / 正文；kind 决定 Enter 行为）。
_SKILL_FIELDS = [
    {
        "key": "name", "label": "名称", "kind": "text", "required": True,
        "hint": "kebab-case，如 my-skill（改名会同步重命名文件/目录）",
    },
    {
        "key": "description", "label": "描述", "kind": "text", "required": True,
        "hint": "一句话描述（frontmatter description，必填）",
    },
    {
        "key": "when_to_use", "label": "何时使用", "kind": "text",
        "hint": "路由提示（frontmatter whenToUse，可留空）",
    },
    {
        "key": "model_invocable", "label": "模型可调用", "kind": "bool",
        "hint": "Enter 切换（关闭写入 disable-model-invocation: true）",
    },
    {
        "key": "user_invocable", "label": "用户可调用", "kind": "bool",
        "hint": "Enter 切换（关闭写入 user-invocable: false）",
    },
    {
        "key": "content", "label": "正文", "kind": "body",
        "hint": "Enter 打开外部编辑器（$EDITOR，默认 vim）编辑 Markdown 正文",
    },
]

#: 字段输入缓冲上限（字符数）。
_FIELD_MAX_LEN = {"name": 64, "description": 512, "when_to_use": 512}

_MAX_DETAIL_ROWS = 3000


def _skill_search_text(entry: dict) -> str:
    if not isinstance(entry, dict):
        return ""
    return f"{entry.get('name', '')} {entry.get('description', '')} {entry.get('source', '')}"


def _detail_rows(entry: dict | None, right_w: int) -> list:
    """选中技能 → 详情行（含正文）。"""
    if entry is None:
        return [[StyledRun("无选中技能", _S_HINT)]]
    rows: list = []
    header = [StyledRun(str(entry.get("name", "")), _S_TITLE)]
    for line in wrap_runs_by_width(header, max(1, right_w)):
        rows.append(list(line.runs))
    rows.append([StyledRun("\u2500" * max(1, right_w - 1), _S_SEP)])
    fields = [
        ("来源", entry.get("source", "")),
        ("提供方", entry.get("provider", "")),
        ("路径", entry.get("path", "") or "(运行时)"),
        ("模型可调用", "是" if entry.get("model_invocable") else "否"),
        ("用户可调用", "是" if entry.get("user_invocable") else "否"),
        ("何时使用", entry.get("when_to_use", "") or "-"),
        ("描述", entry.get("description", "")),
    ]
    for label, value in fields:
        runs = [
            StyledRun(f"{label}: ", _S_FIELD),
            StyledRun(str(value), _S_VALUE),
        ]
        for line in wrap_runs_by_width(runs, max(1, right_w)):
            rows.append(list(line.runs))
    rows.append([StyledRun("\u2500" * max(1, right_w - 1), _S_SEP)])
    content = _skill_content(str(entry.get("name", "")))
    if not content:
        rows.append([StyledRun("(无正文)", _S_HINT)])
    else:
        for seg in content.split("\n"):
            runs = [StyledRun(seg, _S_BODY if seg else None)]
            for line in wrap_runs_by_width(runs, max(1, right_w)):
                rows.append(list(line.runs))
            if len(rows) > _MAX_DETAIL_ROWS:
                rows = rows[:_MAX_DETAIL_ROWS]
                rows.append([StyledRun("\u2026 内容过长，已截断", _S_HINT)])
                break
    return rows


def _skill_registry():
    """返回技能注册表（延迟导入：便于测试替换与避免模块加载期副作用）。"""
    from src.skills import default_registry

    return default_registry()


def _skill_content(name: str) -> str:
    """按名加载技能正文（失败返回空串）。"""
    if not name:
        return ""
    try:
        definition = _skill_registry().get(name)
        return str(getattr(definition, "content", "") or "") if definition else ""
    except Exception:
        return ""


# ═══════════════════════════════════════════════════════════
# 新增 / 编辑表单（模块级纯逻辑，便于单测）
# ═══════════════════════════════════════════════════════════


def _form_field_index(sv) -> int:
    """当前选中字段下标（钳制到 ``[0, len(_SKILL_FIELDS)-1]``）。"""
    return clamp_index(getattr(sv, "form_selected", 0), len(_SKILL_FIELDS))


def _current_field(sv) -> dict | None:
    """当前选中字段定义（异常/越界回退首字段）。"""
    idx = _form_field_index(sv)
    return _SKILL_FIELDS[idx] if _SKILL_FIELDS else None


def _on_form_navigate(sv, idx) -> None:
    """字段列表导航回调（ListView onNavigate）。"""
    if sv is None:
        return
    sv.form_selected = clamp_index(idx, len(_SKILL_FIELDS))


def _empty_form_values() -> dict:
    return {
        "name": "",
        "description": "",
        "when_to_use": "",
        "model_invocable": True,
        "user_invocable": True,
        "content": "",
    }


def _normalize_form_values(values) -> dict:
    """表单值归一化（缺失键补默认值；布尔字段转 bool）。"""
    src = values if isinstance(values, dict) else {}
    out = _empty_form_values()
    for key in ("name", "description", "when_to_use", "content"):
        out[key] = str(src.get(key, "") or "")
    out["model_invocable"] = bool(src.get("model_invocable", True))
    out["user_invocable"] = bool(src.get("user_invocable", True))
    return out


def _entry_form_values(entry: dict) -> tuple[dict, str, str]:
    """技能条目 → ``(表单初值, 文件路径, 错误文本)``。

    正文与调用开关按名从注册表读取完整定义（条目摘要不含正文）；
    运行时技能（无 path）或文件读取失败返回错误文本。
    """
    name = str(entry.get("name", "") or "")
    path = str(entry.get("path", "") or "")
    if not path:
        return {}, "", "运行时技能不可编辑（无技能文件）"
    try:
        definition = _skill_registry().get(name)
    except Exception:
        definition = None
    if definition is None:
        return {}, "", f"无法读取技能文件：{name}"
    invocation = getattr(definition, "invocation", None)
    values = {
        "name": str(getattr(definition, "name", "") or name),
        "description": str(getattr(definition, "description", "") or ""),
        "when_to_use": str(getattr(definition, "when_to_use", "") or ""),
        "model_invocable": bool(getattr(invocation, "model_invocable", True)),
        "user_invocable": bool(getattr(invocation, "user_invocable", True)),
        "content": str(getattr(definition, "content", "") or ""),
    }
    return values, str(getattr(definition, "path", "") or path), ""


def _start_skill_form(sv, *, entry: dict | None) -> None:
    """打开表单（entry=None → 新增；否则编辑该技能）。"""
    if sv is None:
        return
    sv.edit_error = ""
    sv.help_open = False
    sv.help_scroll = 0
    sv.search_mode = False
    sv.form_edit_value = ""
    sv.form_edit_cursor = 0
    sv.form_selected = 0
    if entry is None:
        sv.editing = True
        sv.edit_mode = "form"
        sv.form_is_new = True
        sv.form_target = ""
        sv.form_path = ""
        sv.form_values = _empty_form_values()
        sv.pane = "list"
        sv.status_message = "新增技能：填写字段后按 s 保存 · Esc 取消"
        return
    values, path, err = _entry_form_values(entry)
    if err:
        sv.status_message = err
        return
    sv.editing = True
    sv.edit_mode = "form"
    sv.form_is_new = False
    sv.form_target = str(entry.get("name", "") or "")
    sv.form_path = path
    sv.form_values = values
    sv.pane = "list"
    sv.status_message = ""
    return


def _exit_skill_form(sv) -> None:
    """退出表单并复位表单状态字段。"""
    if sv is None:
        return
    sv.editing = False
    sv.edit_mode = ""
    sv.form_values = {}
    sv.form_selected = 0
    sv.form_edit_value = ""
    sv.form_edit_cursor = 0
    sv.form_is_new = False
    sv.form_target = ""
    sv.form_path = ""
    sv.edit_error = ""
    sv.help_open = False
    sv.help_scroll = 0


def _validate_skill_form(values: dict, entries: list, *, is_new: bool,
                        original_name: str = "") -> tuple[str, str]:
    """表单校验 → ``(规范技能名, 错误文本)``（错误为空 = 合法）。

    基本字段复用 ``validate_skill_fields``（kebab-case / 长度 / 描述必填）；
    重名检查按当前列表条目：新增总检查，编辑仅在改名时检查（排除自身）。
    """
    name = str(values.get("name", "") or "").strip()
    description = " ".join(str(values.get("description", "") or "").split())
    err = validate_skill_fields(name, description)
    if err:
        return name, err
    if is_new or name != original_name:
        for entry in entries or []:
            if isinstance(entry, dict) and str(entry.get("name", "") or "") == name:
                return name, f"技能已存在：{name}"
    return name, ""


def _form_display_value(sv, field: dict) -> str:
    """表单字段显示值（布尔 → 是/否；正文 → 行数/字符数摘要）。"""
    key = str(field.get("key", ""))
    values = getattr(sv, "form_values", None) or {}
    value = values.get(key)
    kind = field.get("kind", "text")
    if kind == "bool":
        return "是" if bool(value) else "否"
    text_value = "" if value is None else str(value)
    if kind == "body":
        body = str(text_value or "")
        if not body.strip():
            return "(空 · Enter 打开外部编辑器)"
        return f"({len(body.splitlines())} 行 · {len(body)} 字符 · Enter 打开外部编辑器)"
    return text_value if text_value else "(空)"


def _edit_body_text(sv) -> None:
    """打开外部编辑器（``EDITOR``，默认 vim）编辑正文 → 回填 form_values。"""
    if sv is None:
        return
    values = dict(getattr(sv, "form_values", None) or {})
    current = str(values.get("content", "") or "")
    edited = run_external_editor(current)
    if edited is None:
        sv.edit_error = "外部编辑器不可用（请设置 EDITOR 环境变量，默认 vim）"
        return
    values["content"] = edited
    sv.form_values = values
    sv.edit_error = ""
    sv.status_message = "正文已更新（按 s 保存）"


def _begin_field_input(sv) -> None:
    """Enter：按字段类型进入输入 / 切换布尔开关 / 打开外部编辑器。"""
    if sv is None:
        return
    field = _current_field(sv)
    if field is None:
        return
    key = str(field.get("key", ""))
    kind = field.get("kind", "text")
    if kind == "bool":
        values = dict(getattr(sv, "form_values", None) or {})
        values[key] = not bool(values.get(key, True))
        sv.form_values = values
        sv.edit_error = ""
        sv.status_message = f"{field.get('label', key)}：{'是' if values[key] else '否'}"
        return
    if kind == "body":
        _edit_body_text(sv)
        return
    values = getattr(sv, "form_values", None) or {}
    value = str(values.get(key, "") or "")
    sv.edit_mode = "field"
    sv.form_edit_value = value
    sv.form_edit_cursor = len(value)
    sv.edit_error = ""
    sv.status_message = ""


def _handle_field_input(event, sv) -> bool:
    """单行字段输入按键处理（Enter 提交回 form_values · Esc 取消）。"""
    if sv is None:
        return False
    field = _current_field(sv)
    if field is None:
        sv.edit_mode = "form"
        return True
    key = str(field.get("key", ""))
    value = str(getattr(sv, "form_edit_value", "") or "")
    cursor = getattr(sv, "form_edit_cursor", len(value))
    max_len = int(_FIELD_MAX_LEN.get(key, 512))
    value, cursor, action = text_input_event(event, value, cursor, max_len)
    if action == "cancel":
        sv.edit_mode = "form"
        sv.form_edit_value = ""
        sv.form_edit_cursor = 0
        sv.status_message = "已取消字段编辑"
        return True
    if action == "confirm":
        values = dict(getattr(sv, "form_values", None) or {})
        values[key] = value
        sv.form_values = values
        sv.edit_mode = "form"
        sv.form_edit_value = ""
        sv.form_edit_cursor = 0
        sv.edit_error = ""
        return True
    sv.form_edit_value = value
    sv.form_edit_cursor = cursor
    return True


def _commit_skill_form(sv) -> bool:
    """校验并保存表单（新增 → create_skill；编辑 → update_skill）。

    Returns:
        True — 保存成功并退出表单（递增 refresh_seq 让命令线程重建列表）；
        False — 校验 / 写盘失败（保留表单与输入，错误写入 ``edit_error``）。
    """
    if sv is None:
        return False
    values = _normalize_form_values(getattr(sv, "form_values", None) or {})
    is_new = bool(getattr(sv, "form_is_new", False))
    target = str(getattr(sv, "form_target", "") or "")
    entries = list(getattr(sv, "entries", None) or [])
    name, err = _validate_skill_form(
        values, entries, is_new=is_new, original_name=target,
    )
    if err:
        sv.edit_error = err
        return False
    description = " ".join(str(values.get("description", "") or "").split())
    when_to_use = " ".join(str(values.get("when_to_use", "") or "").split())
    content = str(values.get("content", "") or "")
    model_invocable = bool(values.get("model_invocable", True))
    user_invocable = bool(values.get("user_invocable", True))
    try:
        if is_new:
            create_skill(
                _skill_registry().skills_dir(),
                name=name,
                description=description,
                when_to_use=when_to_use,
                model_invocable=model_invocable,
                user_invocable=user_invocable,
                content=content,
            )
            msg = f"已新增技能 {name}"
        else:
            path = str(getattr(sv, "form_path", "") or "")
            if not path:
                sv.edit_error = "技能缺少文件路径，无法保存"
                return False
            update_skill(
                path,
                old_name=target,
                name=name,
                description=description,
                when_to_use=when_to_use,
                model_invocable=model_invocable,
                user_invocable=user_invocable,
                content=content,
            )
            msg = f"已保存技能 {name}"
    except SkillStoreError as exc:
        sv.edit_error = str(exc)
        return False
    except Exception as exc:  # noqa: BLE001 - 磁盘/模块异常给出可见错误
        sv.edit_error = f"保存失败：{exc}"
        return False
    _exit_skill_form(sv)
    try:
        sv.reset_search()
    except Exception:
        pass
    sv.pane = "list"
    sv.status_message = msg
    sv.focus_name = name
    sv.refresh_seq = int(getattr(sv, "refresh_seq", 0) or 0) + 1
    return True


def _handle_form_event(event, sv) -> bool:
    """表单模式（字段列表）按键处理；导航键放行给 ListView。"""
    if sv is None:
        return False
    kind = getattr(event, "kind", "")
    ch = char_of(event)
    if bool(getattr(sv, "help_open", False)):
        if is_modal_close_key(event) or (kind == "char" and ch in _HELP_CHARS):
            sv.help_open = False
            sv.help_scroll = 0
            return True
        return False
    if is_modal_close_key(event):
        _exit_skill_form(sv)
        sv.status_message = "已取消编辑"
        return True
    if kind == "char" and ch in _HELP_CHARS:
        sv.help_open = True
        sv.help_scroll = 0
        return True
    if kind == "enter":
        _begin_field_input(sv)
        return True
    if kind == "char" and ch in ("s", "S"):
        _commit_skill_form(sv)
        return True
    return False


def _handle_skill_paste(sv, visible: bool, text: str) -> bool:
    """字段输入粘贴（单行化、按字段上限截断、光标处插入）。"""
    if not visible or sv is None:
        return False
    if not getattr(sv, "editing", False) or getattr(sv, "edit_mode", "") != "field":
        return False
    field = _current_field(sv)
    key = str((field or {}).get("key", ""))
    max_len = int(_FIELD_MAX_LEN.get(key, 512))
    paste = sanitize_paste(text, multiline=False)
    if not paste:
        return True
    value = str(getattr(sv, "form_edit_value", "") or "")
    remaining = max_len - len(value)
    if remaining > 0:
        try:
            cur = int(getattr(sv, "form_edit_cursor", len(value)) or 0)
        except (TypeError, ValueError, OverflowError):
            cur = len(value)
        cur = max(0, min(cur, len(value)))
        insert = paste[:remaining]
        sv.form_edit_value = value[:cur] + insert + value[cur:]
        sv.form_edit_cursor = cur + len(insert)
    return True


def _make_field_renderer(width: int, label_w: int, sv):
    """表单字段行渲染器（ListView renderItem）。"""

    def _render_field(field, i, is_sel):
        key = str(field.get("key", ""))
        label = str(field.get("label", key))
        runs = [
            StyledRun("\u25b6 " if is_sel else "  ", _S_SEL_MARK if is_sel else None),
            StyledRun(pad_to_width(label, label_w), _S_FIELD),
            StyledRun(": ", _S_HINT),
            StyledRun(_form_display_value(sv, field), _S_VALUE),
        ]
        if field.get("required"):
            runs.append(StyledRun(" *", _S_WARN))
        if width > 0:
            runs = truncate_runs(runs, width)
        if is_sel:
            runs = [StyledRun(r.text, (r.style or Style()).merge(_S_SEL_BG)) for r in runs]
        return h(TEXT, {"styled": runs, "height": 1, "key": f"skv-field-{i}"})

    return _render_field


def SkillView(props) -> object:
    """技能浏览器视图组件（模态全屏视图）。"""
    model = props["model"]
    width = props.get("width", 0) or 0
    sv = getattr(model, "skill_view", None)
    visible = bool(sv is not None and sv.visible and not sv.done)
    entries = list(getattr(sv, "entries", None) or []) if sv is not None else []
    help_open = bool(getattr(sv, "help_open", False)) if sv is not None else False
    search_mode = bool(getattr(sv, "search_mode", False)) if sv is not None else False
    pattern = (getattr(sv, "search_pattern", "") or "") if sv is not None else ""
    filter_on = bool(getattr(sv, "search_filter", False)) if sv is not None else False
    matches = list(getattr(sv, "search_matches", None) or []) if sv is not None else []
    status_message = (getattr(sv, "status_message", "") or "") if sv is not None else ""
    input_mode = (getattr(sv, "input_mode", "") or "") if sv is not None else ""
    input_value = (getattr(sv, "input_value", "") or "") if sv is not None else ""
    busy = bool(getattr(sv, "busy", False)) if sv is not None else False
    editing = bool(getattr(sv, "editing", False)) if sv is not None else False
    edit_mode = (getattr(sv, "edit_mode", "") or "") if sv is not None else ""
    form_is_new = bool(getattr(sv, "form_is_new", False)) if sv is not None else False
    form_target = (getattr(sv, "form_target", "") or "") if sv is not None else ""
    edit_error = (getattr(sv, "edit_error", "") or "") if sv is not None else ""
    form_selected = (
        clamp_index(getattr(sv, "form_selected", 0), len(_SKILL_FIELDS))
        if sv is not None else 0
    )

    allowed = None
    if filter_on and pattern and matches:
        allowed = set(matches)
    index_map = [i for i in range(len(entries)) if allowed is None or i in allowed]
    items = [entries[i] for i in index_map]
    total = len(items)
    sel = 0
    if total:
        try:
            sel = max(0, min(int(getattr(sv, "selected", 0) or 0), total - 1))
        except (TypeError, ValueError):
            sel = 0
    if sv is not None and sel != getattr(sv, "selected", None):
        sv.selected = sel
    entry = items[sel] if total else None

    pane = getattr(sv, "pane", "list") if sv is not None else "list"
    if pane not in ("list", "detail"):
        pane = "list"
    if help_open and not editing:
        pane = "detail"

    left_w, right_w = split_panes(width, fallback=(34, 48))
    # 状态行：已执行搜索（pattern）或操作反馈存在即渲染。
    status_line = bool(pattern or status_message)
    extra_rows = (
        (1 if search_mode else 0)
        + (1 if input_mode else 0)
        + (1 if status_line else 0)
    )
    vh = max(4, viewport_rows() - extra_rows)

    # ── 右栏内容（**单一** use_memo：hook 调用必须无条件且数量恒定）──
    # ★ 修复（2026-10）：修复前帮助面板分支跳过 ``use_memo``——按 ``?`` 打开
    #   帮助时 hook 序列变化 → ``HookStateError``（视图渲染异常）。
    def _content_rows() -> list:
        if editing:
            return []
        if help_open:
            return help_panel_rows(
                _KEYMAP, right_w, key_style=_S_WARN, group_style=_S_TAG,
                desc_style=_S_VALUE, sep_style=_S_SEP,
            )
        return _detail_rows(entry, right_w)

    content_rows = use_memo(
        _content_rows,
        (help_open, right_w, memo_key(entry),
         1 if editing else 0,
         getattr(sv, "refresh_seq", 0) or 0,
         getattr(sv, "applied_seq", 0) or 0),
    )
    total_content = len(content_rows)
    cursor, scroll = resolve(
        getattr(sv, "cursor", 0) or 0, getattr(sv, "scroll", 0) or 0,
        total_content, max(1, vh),
    )
    if sv is not None:
        sv.cursor = cursor
        sv.scroll = scroll

    _pane_state = PaneState(
        lambda: getattr(sv, "cursor", 0) or 0,
        lambda v: setattr(sv, "cursor", v),
        lambda: getattr(sv, "scroll", 0) or 0,
        lambda v: setattr(sv, "scroll", v),
    )

    def _row_of(orig: int) -> int:
        try:
            return index_map.index(orig)
        except ValueError:
            return 0

    def _select_row(row: int) -> None:
        if sv is None:
            return
        sv.selected = row
        sv.cursor = 0
        sv.scroll = 0

    def _apply(report: dict) -> None:
        if sv is None:
            return
        sv.applied = report
        sv.applied_seq += 1

    def _handle(event) -> bool:
        if not visible or sv is None:
            return False
        ch = char_of(event)

        if busy:
            # 操作进行中：仅允许 Esc 关闭
            if is_modal_close_key(event):
                sv.try_set_final("cancel")
                return True
            return True

        # ── 新增 / 编辑表单（独占按键；导航键放行给字段 ListView） ──
        if getattr(sv, "editing", False):
            if getattr(sv, "edit_mode", "") == "field":
                return _handle_field_input(event, sv)
            return _handle_form_event(event, sv)

        # ── 输入模式（安装 owner/repo） ──
        if getattr(sv, "input_mode", ""):
            if event.kind == "escape":
                sv.input_mode = ""
                sv.status_message = "已取消"
                return True
            if event.kind == "backspace":
                v = getattr(sv, "input_value", "") or ""
                if v:
                    sv.input_value = v[:-1]
                return True
            if event.kind == "enter":
                spec = (getattr(sv, "input_value", "") or "").strip()
                mode = getattr(sv, "input_mode", "")
                if spec:
                    _apply({"action": mode, "spec": spec})
                    sv.status_message = "正在处理…"
                else:
                    sv.status_message = "输入不能为空"
                sv.input_mode = ""
                return True
            if event.kind == "char":
                if ch and "\n" not in ch and "\r" not in ch:
                    v = getattr(sv, "input_value", "") or ""
                    if len(v) < 120:
                        sv.input_value = v + ch
                return True
            return True

        verdict = handle_search_input(event, sv, max_len=SEARCH_QUERY_MAX)
        if verdict == "cancel":
            sv.search_mode = False
            sv.search_query = ""
            return True
        if verdict == "run":
            run_search(sv, entries, getattr(sv, "search_query", "") or "",
                       _skill_search_text, on_first=lambda i: _select_row(_row_of(i)),
                       label="匹配")
            return True
        if verdict == "consume":
            return True

        if is_modal_close_key(event):
            if getattr(sv, "help_open", False):
                sv.help_open = False
                sv.pane = "list"
                sv.cursor = 0
                sv.scroll = 0
                return True
            sv.try_set_final("cancel")
            return True

        if event.kind == "char":
            if ch in _HELP_CHARS:
                sv.help_open = not bool(sv.help_open)
                sv.pane = "detail" if sv.help_open else "list"
                sv.cursor = 0
                sv.scroll = 0
                return True
            if ch == "/":
                sv.search_mode = True
                sv.search_query = getattr(sv, "search_pattern", "") or ""
                return True
            if ch in ("n", "N", "p") and bool(getattr(sv, "search_pattern", "")):
                jump_match(sv, 1 if ch == "n" else -1,
                           on_jump=lambda i: _select_row(_row_of(i)))
                return True
            if ch == "f":
                if pattern and matches:
                    sv.search_filter = not bool(sv.search_filter)
                    sv.status_message = "过滤开启" if sv.search_filter else "过滤关闭"
                else:
                    sv.status_message = "过滤需先搜索且有匹配"
                return True
            if ch == "a":
                _start_skill_form(sv, entry=None)
                return True
            if ch == "e":
                if entry is None:
                    sv.status_message = "没有可编辑的技能（按 a 新增）"
                else:
                    _start_skill_form(sv, entry=entry)
                return True
            if ch == "i":
                sv.input_mode = "install"
                sv.input_value = ""
                return True
            if ch == "u" and entry is not None:
                _apply({"action": "update", "target": str(entry.get("name", ""))})
                sv.status_message = "正在更新…"
                return True
            if ch == "x" and entry is not None:
                target = str(entry.get("name", ""))
                if getattr(sv, "delete_confirm", "") == target:
                    _apply({"action": "remove", "target": target})
                    sv.status_message = "正在卸载…"
                else:
                    sv.delete_confirm = target
                    sv.status_message = f"再按 x 确认卸载「{target}」"
                return True
            if ch == "r":
                sv.refresh_seq += 1
                sv.status_message = "已刷新"
                return True

        if pane == "list":
            if event.kind == "enter" or (event.kind == "char" and ch == "l"):
                sv.pane = "detail"
                sv.help_open = False
                return True
            return False

        if event.kind == "char" and ch == "h":
            if getattr(sv, "help_open", False):
                sv.help_open = False
                return True
            sv.pane = "list"
            return True
        if handle_nav(event, _pane_state, total_content, max(1, vh)):
            return True
        return False

    use_input(_handle, visible)
    usePaste(
        lambda text: _handle_skill_paste(sv, visible, text),
        {"isActive": bool(
            visible and sv is not None and editing and edit_mode == "field"
        )},
    )
    use_modal_scope(visible)

    if not visible or sv is None:
        return empty_modal_frame()

    # ── 新增 / 编辑表单（整屏字段列表 + 底部输入行 / 提示） ──
    if editing:
        form_help = bool(help_open)
        alt_msg = edit_error or status_message
        show_status_row = bool(alt_msg) and not form_help
        show_input_row = (edit_mode == "field") and not form_help
        form_extra = (1 if show_status_row else 0) + (1 if show_input_row else 0) + 1
        form_vh = max(4, viewport_rows() - form_extra)
        if form_help:
            form_help_rows = help_panel_rows(
                _KEYMAP, width, key_style=_S_WARN, group_style=_S_TAG,
                desc_style=_S_VALUE, sep_style=_S_SEP,
            )
            help_cursor = clamp_index(
                getattr(sv, "help_scroll", 0), len(form_help_rows),
            )

            def _render_form_help(row_runs, i, is_sel):
                return h(TEXT, {"styled": row_runs, "height": 1, "key": f"skv-help-{i}"})

            ledger = h(ListView, {
                "items": form_help_rows,
                "height": form_vh,
                "width": width if width > 0 else None,
                "cursor": help_cursor,
                "renderItem": _render_form_help,
                "onNavigate": lambda idx: setattr(sv, "help_scroll", int(idx)),
                "focus": visible and form_help,
            })
        else:
            label_w = max(
                (wcswidth_simple(str(f.get("label", ""))) for f in _SKILL_FIELDS),
                default=8,
            ) + 2
            field_renderer = _make_field_renderer(width, label_w, sv)
            ledger = h(ListView, {
                "items": list(_SKILL_FIELDS),
                "height": form_vh,
                "width": width if width > 0 else None,
                "cursor": form_selected,
                "renderItem": field_renderer,
                "onNavigate": lambda idx: _on_form_navigate(sv, idx),
                "focus": visible and edit_mode == "form" and not form_help,
            })

        if form_help:
            form_hint = "  帮助面板 · ↑↓/jk 滚动 · ? / Esc 关闭"
            form_segs: list = []
        elif edit_mode == "field":
            field = _current_field(sv)
            label = str((field or {}).get("label", "") or "字段")
            form_hint = f"  输入{label} · Enter 确认 · Esc 取消"
            form_segs = []
        else:
            title = "新增技能" if form_is_new else "编辑技能"
            form_hint = f"  {title} · ↑↓/jk 字段 · Enter 编辑/切换 · s 保存 · Esc 取消"
            form_segs = [f" · {form_target}"] if (not form_is_new and form_target) else []
        form_header = build_header_runs(
            "\u258d\U0001f9e9 技能浏览器", _S_TITLE, form_segs, form_hint, width,
            hint_style=_S_HINT, sep_style=_S_SEP,
        )
        form_children: list = [
            h(TEXT, {"styled": form_header, "height": 1, "key": "skv-header"}),
            h(Row, None, [ledger]),
        ]
        if show_status_row:
            msg_runs = status_runs(
                [], style=_S_STATUS, message=alt_msg,
                message_style=_S_WARN if edit_error else _S_OK, width=width,
            )
            if msg_runs:
                form_children.append(h(TEXT, {
                    "styled": msg_runs, "height": 1, "key": "skv-form-status",
                }))
        if show_input_row:
            field = _current_field(sv)
            label = str((field or {}).get("label", ""))
            raw = str(getattr(sv, "form_edit_value", "") or "")
            prompt = f"  \u258d \u270e {label}: {raw}\u258f"
            if width > 0:
                prompt = truncate_width(prompt, width)
            form_children.append(h(TEXT, {
                "children": prompt, "style": _S_PROMPT, "height": 1,
                "key": "skv-field-input",
            }))
        if form_help:
            bottom_hint = "↑↓/jk 滚动 · ? / Esc 关闭"
        elif edit_mode == "field":
            field = _current_field(sv)
            bottom_hint = str((field or {}).get("hint", "") or "") or "Enter 确认 · Esc 取消"
        else:
            bottom_hint = "Enter 编辑字段 · s 保存 · Esc 取消"
        bottom_hint_text = f"  {bottom_hint}"
        if width > 0:
            bottom_hint_text = truncate_width(bottom_hint_text, width)
        form_children.append(h(TEXT, {
            "children": bottom_hint_text, "style": _S_HINT, "height": 1,
            "key": "skv-form-hint",
        }))
        return h(Column, None, form_children)

    matched_set = set(matches) if (pattern and matches) else set()
    cur_match_entry = -1
    if matched_set and 0 <= getattr(sv, "search_idx", -1) < len(matches):
        cur_match_entry = matches[sv.search_idx]
    delete_confirm = (getattr(sv, "delete_confirm", "") or "") if sv is not None else ""

    def _render_left(item, idx, is_sel):
        e = item if isinstance(item, dict) else {}
        orig_idx = int(e.get("_index", idx))
        marks = ""
        if e.get("model_invocable"):
            marks += "M"
        if e.get("user_invocable"):
            marks += "U"
        runs = [
            StyledRun("\u25b6 " if is_sel else "  ", _S_SEL_MARK if is_sel else None),
            StyledRun(str(e.get("name", "")), _S_NAME),
            StyledRun("  " + str(e.get("source", "")), _S_TAG),
            StyledRun("  " + marks, _S_DIMTAG),
        ]
        if left_w > 0:
            runs = truncate_runs(runs, left_w)
        bg = None
        if delete_confirm and str(e.get("name", "")) == delete_confirm:
            bg = _S_MATCH_CUR_BG
        elif orig_idx == cur_match_entry:
            bg = _S_MATCH_CUR_BG
        elif orig_idx in matched_set:
            bg = _S_MATCH_BG
        elif is_sel:
            bg = _S_SEL_BG
        if bg is not None:
            runs = [StyledRun(r.text, (r.style or Style()).merge(bg)) for r in runs]
        return h(TEXT, {"styled": runs, "height": 1, "key": f"skv-{idx}"})

    display_items = [{**e, "_index": index_map[idx]} for idx, e in enumerate(items)]

    ledger = h(ListView, {
        "items": display_items,
        "height": vh,
        "width": left_w,
        "cursor": sel if total else 0,
        "renderItem": _render_left,
        "onNavigate": lambda idx: _select_row(int(idx)),
        "focus": visible and pane == "list" and not search_mode and not input_mode,
    })

    right_children: list = []
    window = content_rows[scroll:scroll + max(1, vh)]
    for i, runs in enumerate(window):
        abs_idx = scroll + i
        is_cur = pane == "detail" and abs_idx == cursor
        if is_cur:
            runs = [StyledRun(r.text, (r.style or Style()).merge(_S_INSP_BG)) for r in runs]
        right_children.append(h(TEXT, {
            "styled": runs, "height": 1, "key": f"skv-f-{abs_idx}",
        }))

    if busy:
        hint = "  处理中… 请稍候"
    elif input_mode:
        hint = "  输入仓库（owner/repo）· Enter 提交 · Esc 取消"
    elif search_mode:
        hint = "  输入搜索词 · Enter 执行 · Esc 取消"
    elif help_open:
        hint = "  帮助面板 · ? / Esc 关闭"
    elif pane == "detail":
        hint = "  jk 滚动 · h 列表 · e 编辑 · i 安装 · u 更新 · x 卸载 · ? 帮助 · Esc 关闭"
    else:
        hint = "  ↑↓/jk 选择 · Enter 详情 · a 新增 · e 编辑 · i 安装 · u 更新 · x 卸载 · r 刷新 · / 搜索 · ? 帮助"
    segs = [f" · {total} 个技能"]
    if filter_on and pattern:
        segs.append(f" · 过滤 {len(matches)}/{len(entries)}")
    header_runs = build_header_runs(
        "\u258d\U0001f9e9 技能浏览器", _S_TITLE, segs, hint, width,
        hint_style=_S_HINT, sep_style=_S_SEP,
    )

    children: list = [
        h(TEXT, {"styled": header_runs, "height": 1, "key": "skv-header"}),
        h(Row, None, [
            ledger,
            pane_divider(max(vh, len(right_children)), _S_SEP),
            h(Column, {"width": right_w}, right_children),
        ]),
    ]
    parts: list = []
    if pattern:
        n = len(matches)
        idx = getattr(sv, "search_idx", -1)
        parts.append(f"/{pattern}  {(idx + 1) if 0 <= idx < n else 0}/{n}")
    sruns = status_runs(
        parts, style=_S_STATUS, message=status_message,
        message_style=_S_WARN if ("确认" in status_message or "失败" in status_message) else _S_OK,
        width=width,
    )
    if sruns:
        children.append(h(TEXT, {"styled": sruns, "height": 1, "key": "skv-status"}))
    if input_mode:
        children.append(h(TEXT, {
            "children": f"安装: {input_value}\u258f", "style": _S_PROMPT,
            "height": 1, "key": "skv-input",
        }))
    if search_mode:
        q = getattr(sv, "search_query", "") or ""
        children.append(h(TEXT, {
            "children": f"/{q}\u258f", "style": _S_PROMPT, "height": 1, "key": "skv-search",
        }))
    return h(Column, None, children)
