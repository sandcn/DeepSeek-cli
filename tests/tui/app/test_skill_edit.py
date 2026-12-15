"""技能浏览器新增 / 编辑功能测试 — store 写盘契约 + SkillView 表单交互。

不启动真实 TUI：
  - ``src.skills.store`` 直接写临时目录（新建 / 编辑 / 改名 / frontmatter 保留）；
  - ``SkillView`` 用 Reconciler + 输入 router 挂载（与 /theme 编辑测试同一
    范式），外部编辑器经 monkeypatch 替换（不启动 vim）；
  - ``_skill_cmd._tick_refresh`` 验证刷新后定位 ``focus_name`` 且不覆盖保存消息。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.core.commands import _skill_cmd
from src.skills import discovery, store
from src.tui.app import skill_view
from src.tui.app._state_types import SkillViewState
from src.tui.app.skill_view import (
    SkillView,
    _current_field,
    _handle_skill_paste,
    _validate_skill_form,
)
from src.tui.ink import components as _components
from src.tui.ink import h
from src.tui.ink.helpers import strip_ansi
from src.tui.ink.reconciler import Reconciler


class _Event:
    """最小按键事件（字段与框架 KeyEvent 对齐）。"""

    def __init__(self, kind: str, char: str = "", modifier: int = 0) -> None:
        self.kind = kind
        self.char = char
        self.modifier = modifier
        self.keycode = 0
        self.kitty_bits = -1
        self.event_type = ""
        self.raw = None


class _FakeSkill:
    """技能定义桩（SkillDefinition 的最小字段面）。"""

    def __init__(
        self, *, name: str, description: str, when_to_use: str = "",
        model_invocable: bool = True, user_invocable: bool = True,
        content: str = "", path: str = "",
    ) -> None:
        self.name = name
        self.description = description
        self.when_to_use = when_to_use or None
        self.invocation = SimpleNamespace(
            model_invocable=model_invocable, user_invocable=user_invocable,
        )
        self.content = content
        self.path = path


class _FakeRegistry:
    """技能注册表桩（只提供视图用到的 skills_dir/get/invalidate）。"""

    def __init__(self, root, definitions=None) -> None:
        self.root = root
        self.definitions = dict(definitions or {})
        self.invalidated = 0

    def skills_dir(self):
        return self.root

    def get(self, name):
        return self.definitions.get(name)

    def invalidate(self) -> None:
        self.invalidated += 1


def _entry(
    *, name: str = "demo", description: str = "演示", source: str = "project",
    path: str = "", when_to_use: str = "", model_invocable: bool = True,
    user_invocable: bool = True,
) -> dict:
    return {
        "name": name,
        "description": description,
        "source": source,
        "provider": "local",
        "path": path,
        "when_to_use": when_to_use,
        "model_invocable": model_invocable,
        "user_invocable": user_invocable,
    }


def _mount(state: SkillViewState, width: int = 100):
    model = SimpleNamespace(skill_view=state)
    element = h(SkillView, {"model": model, "width": width})
    reconciler = Reconciler(None)
    routers: list = []
    reconciler.hook_context.input_router_callback = lambda router: routers.append(router)
    root = Reconciler.create_root()

    def redraw() -> None:
        reconciler.render(root, element, width, 30)

    def press(kind: str, char: str = "", modifier: int = 0) -> bool:
        router = routers[-1] if routers else None
        consumed = bool(router(_Event(kind, char, modifier))) if router is not None else False
        redraw()
        return consumed

    def snapshot() -> str:
        frame = _components.render_frame(root, width)
        return strip_ansi("\n".join(line.render() for line in frame.lines))

    redraw()
    return press, snapshot


def _type(press, text: str) -> None:
    for ch in text:
        press("char", ch)


# ═══════════════════════════════════════════════════════════
# store：新增 / 编辑 / 改名 / frontmatter 保留
# ═══════════════════════════════════════════════════════════


def test_create_skill_writes_directory_package_roundtrip(tmp_path):
    path = store.create_skill(
        tmp_path,
        name="my-skill",
        description="一句话描述",
        when_to_use="需要时使用",
        model_invocable=False,
        user_invocable=False,
        content="# 正文\n步骤一",
    )
    assert path == tmp_path / "my-skill" / "SKILL.md"
    parsed = discovery.parse_skill_file(path)
    assert parsed is not None
    assert parsed.name == "my-skill"
    assert parsed.description == "一句话描述"
    assert parsed.when_to_use == "需要时使用"
    assert parsed.invocation.model_invocable is False
    assert parsed.invocation.user_invocable is False
    assert parsed.content == "# 正文\n步骤一"


def test_create_skill_quotes_special_description_roundtrip(tmp_path):
    desc = "含 # 与: 冒号 的描述"
    path = store.create_skill(tmp_path, name="quote-test", description=desc, content="x")
    parsed = discovery.parse_skill_file(path)
    assert parsed is not None
    assert parsed.description == desc


def test_create_skill_rejects_invalid_and_duplicate(tmp_path):
    with pytest.raises(store.SkillStoreError):
        store.create_skill(tmp_path, name="Bad Name", description="d")
    with pytest.raises(store.SkillStoreError):
        store.create_skill(tmp_path, name="ok-name", description="   ")
    store.create_skill(tmp_path, name="ok-name", description="d")
    with pytest.raises(store.SkillStoreError):
        store.create_skill(tmp_path, name="ok-name", description="d")
    flat = tmp_path / "flat.md"
    flat.write_text("---\nname: flat\ndescription: d\n---\n", encoding="utf-8")
    with pytest.raises(store.SkillStoreError):
        store.create_skill(tmp_path, name="flat", description="d")


def test_update_skill_preserves_extra_and_renames_dir(tmp_path):
    old_dir = tmp_path / "old-name"
    old_dir.mkdir()
    old_file = old_dir / "SKILL.md"
    old_file.write_text(
        "---\n"
        "name: old-name\n"
        "description: 旧描述\n"
        "whenToUse: 旧提示\n"
        "metadata:\n"
        "  author: someone\n"
        "extra-keep: keep-me\n"
        "---\n"
        "旧正文\n",
        encoding="utf-8",
    )
    new_path = store.update_skill(
        old_file,
        old_name="old-name",
        name="new-name",
        description="新描述",
        when_to_use="新提示",
        model_invocable=False,
        user_invocable=True,
        content="新正文",
    )
    assert new_path == tmp_path / "new-name" / "SKILL.md"
    assert not old_dir.exists()
    parsed = discovery.parse_skill_file(new_path)
    assert parsed is not None
    assert parsed.name == "new-name"
    assert parsed.description == "新描述"
    assert parsed.when_to_use == "新提示"
    assert parsed.invocation.model_invocable is False
    assert parsed.content == "新正文"
    assert parsed.metadata == {"author": "someone"}
    assert "extra-keep: keep-me" in new_path.read_text(encoding="utf-8")


def test_update_skill_renames_flat_file_and_keeps_shared_dir_path(tmp_path):
    flat = tmp_path / "flat-old.md"
    flat.write_text("---\nname: flat-old\ndescription: d\n---\n", encoding="utf-8")
    new_flat = store.update_skill(flat, old_name="flat-old", name="flat-new", description="d2")
    assert new_flat == tmp_path / "flat-new.md"
    assert not flat.exists()
    # 共享目录（installed/<owner>__<repo>/SKILL.md）：只改 frontmatter，不动路径
    shared_dir = tmp_path / "installed" / "owner__repo"
    shared_dir.mkdir(parents=True)
    shared = shared_dir / "SKILL.md"
    shared.write_text("---\nname: shared-old\ndescription: d\n---\n", encoding="utf-8")
    after = store.update_skill(shared, old_name="shared-old", name="shared-new", description="d3")
    assert after == shared
    parsed = discovery.parse_skill_file(shared)
    assert parsed is not None
    assert parsed.name == "shared-new"


def test_update_skill_rejects_rename_conflict(tmp_path):
    src = tmp_path / "a"
    src.mkdir()
    file_a = src / "SKILL.md"
    file_a.write_text("---\nname: a\ndescription: d\n---\n", encoding="utf-8")
    (tmp_path / "b").mkdir()
    with pytest.raises(store.SkillStoreError):
        store.update_skill(file_a, old_name="a", name="b", description="d")
    # 目录包改名为已存在的同名扁平技能 → 拒绝
    (tmp_path / "c.md").write_text("---\nname: c\ndescription: d\n---\n", encoding="utf-8")
    with pytest.raises(store.SkillStoreError):
        store.update_skill(file_a, old_name="a", name="c", description="d")
    assert (tmp_path / "a").is_dir()


# ═══════════════════════════════════════════════════════════
# 表单校验
# ═══════════════════════════════════════════════════════════


def test_validate_skill_form_checks_format_and_duplicates():
    entries = [_entry(name="taken")]
    values = {"name": "Bad Name", "description": "d"}
    _, err = _validate_skill_form(values, entries, is_new=True)
    assert "kebab-case" in err
    _, err = _validate_skill_form({"name": "ok", "description": " "}, entries, is_new=True)
    assert "描述" in err
    _, err = _validate_skill_form({"name": "taken", "description": "d"}, entries, is_new=True)
    assert "已存在" in err
    # 编辑同名自身不算冲突；改名成其它已存在技能才冲突
    _, err = _validate_skill_form(
        {"name": "taken", "description": "d"}, entries, is_new=False, original_name="taken",
    )
    assert err == ""
    _, err = _validate_skill_form(
        {"name": "taken", "description": "d"}, entries, is_new=False, original_name="other",
    )
    assert "已存在" in err


# ═══════════════════════════════════════════════════════════
# 视图交互：新增 / 编辑 / 校验 / 外部编辑器 / 取消 / 粘贴
# ═══════════════════════════════════════════════════════════


def test_new_skill_form_creates_directory_package(tmp_path, monkeypatch):
    fake = _FakeRegistry(tmp_path)
    monkeypatch.setattr(skill_view, "_skill_registry", lambda: fake)
    state = SkillViewState(visible=True, entries=[])
    press, snapshot = _mount(state)
    assert "技能浏览器" in snapshot()

    assert press("char", "a") is True
    assert state.editing is True
    assert state.form_is_new is True
    assert state.edit_mode == "form"

    # 名称（第 0 字段）→ Enter 进入输入 → 输入 → Enter 确认
    assert press("enter") is True
    assert state.edit_mode == "field"
    _type(press, "my-skill")
    assert state.form_edit_value == "my-skill"
    press("enter")
    assert state.edit_mode == "form"
    assert state.form_values["name"] == "my-skill"

    # 描述（第 1 字段）
    press("arrow_down")
    assert _current_field(state)["key"] == "description"
    press("enter")
    _type(press, "一句话描述")
    press("enter")
    assert state.form_values["description"] == "一句话描述"

    # 模型可调用开关（第 3 字段）：Enter 切换
    press("arrow_down")
    press("arrow_down")
    assert _current_field(state)["key"] == "model_invocable"
    press("enter")
    assert state.form_values["model_invocable"] is False

    # 保存
    assert press("char", "s") is True
    assert state.editing is False
    assert state.edit_error == ""
    saved = tmp_path / "my-skill" / "SKILL.md"
    assert saved.is_file()
    parsed = discovery.parse_skill_file(saved)
    assert parsed is not None
    assert parsed.name == "my-skill"
    assert parsed.description == "一句话描述"
    assert parsed.invocation.model_invocable is False
    assert state.focus_name == "my-skill"
    assert state.status_message == "已新增技能 my-skill"
    assert state.refresh_seq == 1


def test_edit_skill_form_saves_and_renames(tmp_path, monkeypatch):
    root = tmp_path / "skills"
    root.mkdir()
    old_dir = root / "old-skill"
    old_dir.mkdir()
    path = old_dir / "SKILL.md"
    path.write_text("---\nname: old-skill\ndescription: 旧描述\n---\n旧正文\n", encoding="utf-8")
    definition = _FakeSkill(
        name="old-skill", description="旧描述", content="旧正文", path=str(path),
    )
    fake = _FakeRegistry(root, {"old-skill": definition})
    monkeypatch.setattr(skill_view, "_skill_registry", lambda: fake)
    state = SkillViewState(
        visible=True,
        entries=[_entry(name="old-skill", description="旧描述", path=str(path))],
    )
    press, _ = _mount(state)

    assert press("char", "e") is True
    assert state.editing is True
    assert state.form_is_new is False
    assert state.form_target == "old-skill"
    assert state.form_path == str(path)
    assert state.form_values["content"] == "旧正文"

    # name 改为 new-skill：Ctrl+U 清空后输入
    press("enter")
    press("ctrl_key", "\x15")
    _type(press, "new-skill")
    press("enter")
    assert state.form_values["name"] == "new-skill"

    # description 改为 新描述
    press("arrow_down")
    press("enter")
    press("ctrl_key", "\x15")
    _type(press, "新描述")
    press("enter")

    assert press("char", "s") is True
    assert state.editing is False
    assert state.edit_error == ""
    assert not old_dir.exists()
    new_path = root / "new-skill" / "SKILL.md"
    assert new_path.is_file()
    parsed = discovery.parse_skill_file(new_path)
    assert parsed is not None
    assert parsed.name == "new-skill"
    assert parsed.description == "新描述"
    assert parsed.content == "旧正文"
    assert state.focus_name == "new-skill"
    assert state.status_message == "已保存技能 new-skill"
    assert state.refresh_seq == 1


def test_form_validation_failure_keeps_form_open(tmp_path, monkeypatch):
    fake = _FakeRegistry(tmp_path)
    monkeypatch.setattr(skill_view, "_skill_registry", lambda: fake)
    state = SkillViewState(visible=True, entries=[])
    press, _ = _mount(state)
    press("char", "a")
    press("enter")
    _type(press, "Bad Name")
    press("enter")
    press("char", "s")
    assert state.editing is True
    assert "kebab-case" in state.edit_error
    assert not (tmp_path / "Bad Name").exists()


def test_edit_runtime_skill_is_rejected(tmp_path, monkeypatch):
    fake = _FakeRegistry(tmp_path)
    monkeypatch.setattr(skill_view, "_skill_registry", lambda: fake)
    state = SkillViewState(
        visible=True,
        entries=[_entry(name="runtime-skill", path="")],
    )
    press, _ = _mount(state)
    press("char", "e")
    assert state.editing is False
    assert "不可编辑" in state.status_message


def test_body_field_opens_external_editor(tmp_path, monkeypatch):
    root = tmp_path / "skills"
    path = root / "demo" / "SKILL.md"
    definition = _FakeSkill(
        name="demo", description="演示", content="旧正文", path=str(path),
    )
    fake = _FakeRegistry(root, {"demo": definition})
    monkeypatch.setattr(skill_view, "_skill_registry", lambda: fake)
    calls: list = []

    def fake_editor(text):
        calls.append(text)
        return "# 新正文\n内容"

    monkeypatch.setattr(skill_view, "run_external_editor", fake_editor)
    state = SkillViewState(
        visible=True,
        entries=[_entry(name="demo", description="演示", path=str(path))],
    )
    press, _ = _mount(state)
    press("char", "e")
    press("char", "G")  # 末字段（正文）
    assert _current_field(state)["key"] == "content"
    press("enter")
    assert calls == ["旧正文"]
    assert state.form_values["content"] == "# 新正文\n内容"
    assert state.edit_error == ""


def test_body_field_reports_missing_editor(tmp_path, monkeypatch):
    root = tmp_path / "skills"
    path = root / "demo" / "SKILL.md"
    definition = _FakeSkill(
        name="demo", description="演示", content="旧正文", path=str(path),
    )
    fake = _FakeRegistry(root, {"demo": definition})
    monkeypatch.setattr(skill_view, "_skill_registry", lambda: fake)
    monkeypatch.setattr(skill_view, "run_external_editor", lambda text: None)
    state = SkillViewState(
        visible=True,
        entries=[_entry(name="demo", description="演示", path=str(path))],
    )
    press, _ = _mount(state)
    press("char", "e")
    press("char", "G")
    press("enter")
    assert "外部编辑器不可用" in state.edit_error
    assert state.form_values["content"] == "旧正文"


def test_escape_cancels_form(tmp_path, monkeypatch):
    fake = _FakeRegistry(tmp_path)
    monkeypatch.setattr(skill_view, "_skill_registry", lambda: fake)
    state = SkillViewState(visible=True, entries=[])
    press, _ = _mount(state)
    press("char", "a")
    assert state.editing is True
    assert press("escape") is True
    assert state.editing is False
    assert state.status_message == "已取消编辑"
    assert state.done is False


def test_form_help_toggle_returns_to_form(tmp_path, monkeypatch):
    fake = _FakeRegistry(tmp_path)
    monkeypatch.setattr(skill_view, "_skill_registry", lambda: fake)
    state = SkillViewState(visible=True, entries=[])
    press, snapshot = _mount(state)
    press("char", "a")
    assert press("char", "?") is True
    assert state.help_open is True
    assert "帮助面板" in snapshot()
    assert press("escape") is True
    assert state.help_open is False
    assert state.editing is True
    assert press("escape") is True
    assert state.editing is False


def test_field_input_paste_appends_at_cursor():
    state = SkillViewState(visible=True, editing=True, edit_mode="field")
    state.form_selected = 0
    state.form_edit_value = "ab"
    state.form_edit_cursor = 1
    assert _handle_skill_paste(state, True, "XY") is True
    assert state.form_edit_value == "aXYb"
    assert state.form_edit_cursor == 3
    assert _handle_skill_paste(state, True, "z") is True
    # 非字段输入模式不处理粘贴
    state.edit_mode = "form"
    assert _handle_skill_paste(state, True, "z") is False


# ═══════════════════════════════════════════════════════════
# 命令线程刷新：focus_name 定位 + 不覆盖保存消息
# ═══════════════════════════════════════════════════════════


def test_tick_refresh_locates_focus_name_and_keeps_message(monkeypatch):
    fake = _FakeRegistry("/tmp/nowhere")
    monkeypatch.setattr("src.skills.default_registry", lambda: fake)
    monkeypatch.setattr(
        _skill_cmd, "_build_skill_entries",
        lambda: [{"name": "alpha"}, {"name": "beta"}],
    )
    state = SkillViewState(
        visible=True, refresh_seq=1, focus_name="beta",
        status_message="已保存技能 beta",
    )
    _skill_cmd._tick_refresh(state)
    assert fake.invalidated == 1
    assert state.selected == 1
    assert state.focus_name == ""
    assert state.status_message == "已保存技能 beta"

    # 无 focus_name 且状态为空时回落「已刷新」
    state2 = SkillViewState(visible=True, refresh_seq=1)
    _skill_cmd._tick_refresh(state2)
    assert state2.status_message == "已刷新"


def test_open_skill_ui_wires_setup_and_refresh_tick(monkeypatch):
    """``_open_skill_ui`` 的 setup / tick 闭环：刷新定位 focus_name、保留保存消息。"""
    captured: dict = {}

    def fake_open(ctx, **kwargs):
        state = kwargs["state_cls"](visible=True, seq=1)
        kwargs["setup"](None, state)
        state.refresh_seq = 1
        state.focus_name = "beta"
        state.status_message = "已保存技能 beta"
        kwargs["on_tick"](state)
        captured["state"] = state
        return True

    monkeypatch.setattr(
        "src.core.commands._view_opener.open_fullscreen_view", fake_open,
    )
    fake = _FakeRegistry("/tmp/nowhere")
    monkeypatch.setattr("src.skills.default_registry", lambda: fake)
    monkeypatch.setattr(
        _skill_cmd, "_build_skill_entries",
        lambda: [{"name": "alpha"}, {"name": "beta"}],
    )
    assert _skill_cmd._open_skill_ui(None) is True
    state = captured["state"]
    assert fake.invalidated == 1
    assert state.selected == 1
    assert state.focus_name == ""
    assert state.status_message == "已保存技能 beta"
