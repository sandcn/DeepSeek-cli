"""轨迹视图「全部 agent」面板（``a``）回归测试（2026-12-27）。

用户需求：轨迹 Trace 按 ``a`` 在左边显示所有 agent，并且回车进入对应的
agent。覆盖：

- 数据源 ``build_trace_agents``：主代理恒在首位；活跃 / 最近完成快照 /
  轨迹存档三源合并去重；槽位状态与轨迹体量合并；状态归一化；
- 输入路由（真实 ``Reconciler`` + input router，覆盖 use_input 注册/分发链）：
  - ``a`` 打开面板，选中当前正在查看的 agent；
  - 面板内 ↑↓ / jk 导航更新 ``trace_agent_selected``（不改轨迹台账选择）；
  - Enter 进入选中 agent（子代理 → ``trace_subagent_label``；主代理 → None），
    关闭面板并回到尾部跟随；
  - Esc / Ctrl+H / ``a`` 关闭面板但不退出轨迹视图；
  - 面板打开期间台账命令（x / t 等）被吞掉不生效；
- 渲染辅助：agent 行（名称 / ``[当前]`` 标记）与右栏详情面板文本；
- 表现层键位表 ``TRACE_KEYMAP_DATA`` 收录 ``a``（帮助面板可见）。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.renderer.ansi.helpers import AnsiLine
from src.tui.app import trace_agents
from src.tui.app.model import AppModel, ChatBlock
from src.tui.app.trace_view import TraceView
from src.tui.ink import h, hooks as _hooks
from src.tui.ink.reconciler import Reconciler

_WIDTH = 120
_HEIGHT = 45


def _fixed_agents() -> list[dict]:
    return [
        {"label": "", "name": "main", "agent_type": "main",
         "description": "主代理", "status": "running", "has_trace": True,
         "messages": 0, "tools": 0},
        {"label": "agent-1", "name": "agent-1", "agent_type": "execute",
         "description": "分析代码", "status": "running", "has_trace": True,
         "messages": 2, "tools": 1},
        {"label": "sa-2", "name": "sa-2", "agent_type": "review",
         "description": "测试", "status": "done", "has_trace": False,
         "messages": 0, "tools": 0},
    ]


@pytest.fixture(autouse=True)
def _isolate_subagent_state():
    """隔离子代理轨迹存档与已完成快照（用例间互不污染）。"""
    from src.core.base_agent import _finished_agents
    from src.tui.subagent import SubAgentPanelController

    ctrl = SubAgentPanelController.get_default()
    ctrl.clear_trace_archive()
    _finished_agents.clear()
    yield
    ctrl.clear_trace_archive()
    _finished_agents.clear()


@pytest.fixture
def fixed_agents(monkeypatch):
    agents = _fixed_agents()
    monkeypatch.setattr(
        "src.tui.app.trace_view.build_trace_agents", lambda: agents,
    )
    monkeypatch.setattr(
        "src.tui.app.trace_view.trace_agents_deps", lambda: ("fixed",),
    )
    return agents


def _event(kind: str, char: str = "") -> SimpleNamespace:
    return SimpleNamespace(kind=kind, char=char, modifier=0)


def _model(*, label: str | None = None, pane: str = "ledger") -> AppModel:
    model = AppModel()
    model.trace_open = True
    model.trace_pane = pane
    model.trace_selected = 0
    model.trace_subagent_label = label
    model.blocks = [
        ChatBlock(
            kind="content",
            lines=[AnsiLine.of("line 0")],
            closed=True,
        ),
    ]
    return model


def _harness(model: AppModel):
    routers: list = []
    reconciler = Reconciler(lambda: None)
    reconciler.hook_context.input_router_callback = (
        lambda router: routers.append(router)
    )
    root = Reconciler.create_root()

    def render() -> None:
        reconciler.render(
            root, h(TraceView, {"model": model, "width": _WIDTH}),
            _WIDTH, _HEIGHT,
        )

    render()
    assert routers, "TraceView 未发布输入 router"
    return reconciler, root, routers, render


def _press(reconciler, root, model, routers, event, render) -> bool:
    _hooks.push_context(reconciler.hook_context)
    try:
        consumed = bool(routers[-1](event))
    finally:
        _hooks.pop_context()
    # 每次按键后重绘（router 随 reconciler.render 发布）——与真实渲染循环一致。
    render()
    return consumed


# ── 数据源 ────────────────────────────────────────────


def test_build_trace_agents_merges_active_finished_and_archive(monkeypatch) -> None:
    from src.tui.subagent import SubAgentPanelController

    monkeypatch.setattr(
        "src.core.base_agent.list_active_agents",
        lambda: [
            {"task_id": "main", "agent_type": "main",
             "description": "主代理", "status": "running"},
            {"task_id": "sa-run", "agent_type": "execute",
             "description": "运行中任务", "status": "running"},
            {"task_id": "sa-done", "agent_type": "execute",
             "description": "快照描述", "status": "completed"},
        ],
    )
    SubAgentPanelController.get_default().restore_trace_archive([
        {"label": "sa-done", "description": "槽位描述", "status": "done",
         "agent_type": "execute", "prompt": "任务",
         "messages": [
             {"role": "user", "content": "hi"},
             {"role": "assistant", "content": "ok"},
         ]},
        {"label": "sa-legacy", "description": "历史会话", "status": "completed",
         "agent_type": "review", "prompt": "", "messages": []},
    ])

    agents = trace_agents.build_trace_agents()
    by_label = {entry["label"]: entry for entry in agents}

    # 主代理恒在首位（label 空串 = 主轨迹入口）
    assert agents[0]["label"] == ""
    assert agents[0]["name"] == "main"
    assert agents[0]["status"] == "running"

    # 活跃 / 已完成快照
    assert by_label["sa-run"]["status"] == "running"
    assert by_label["sa-run"]["has_trace"] is False
    assert by_label["sa-done"]["status"] == "done"
    assert by_label["sa-done"]["description"] == "快照描述"

    # 同 label 槽位信息合并（轨迹体量来自槽位）
    assert by_label["sa-done"]["has_trace"] is True
    assert by_label["sa-done"]["messages"] == 2
    assert by_label["sa-done"]["tools"] == 0

    # 轨迹存档中的历史 subagent（无活跃实例）也列出
    assert by_label["sa-legacy"]["description"] == "历史会话"
    assert by_label["sa-legacy"]["agent_type"] == "review"
    assert by_label["sa-legacy"]["status"] == "done"

    # label 去重
    labels = [entry["label"] for entry in agents]
    assert len(labels) == len(set(labels))


def test_build_trace_agents_cancelled_maps_to_fail(monkeypatch) -> None:
    monkeypatch.setattr(
        "src.core.base_agent.list_active_agents",
        lambda: [
            {"task_id": "sa-x", "agent_type": "execute",
             "description": "取消任务", "status": "cancelled"},
        ],
    )
    agents = trace_agents.build_trace_agents()
    by_label = {entry["label"]: entry for entry in agents}
    assert by_label["sa-x"]["status"] == "fail"
    # 活跃表无 main 条目时仍补主代理恒在首位
    assert agents[0]["label"] == ""


@pytest.mark.parametrize("raw,expected", [
    ("completed", "done"),
    ("done", "done"),
    ("failed", "fail"),
    ("cancelled", "fail"),
    ("error", "error"),
    ("running", "running"),
    ("weird-value", "running"),
    ("", "running"),
])
def test_status_normalization(raw: str, expected: str) -> None:
    assert trace_agents._norm_status(raw) == expected


# ── 输入路由 ──────────────────────────────────────────


def test_a_opens_agent_panel_and_selects_current(fixed_agents) -> None:
    model = _model()
    reconciler, root, routers, render = _harness(model)

    consumed = _press(reconciler, root, model, routers, _event("char", "a"), render)

    assert consumed is True
    assert model.trace_agent_panel is True
    assert model.trace_agent_selected == 0  # 当前主轨迹 → 主代理条目
    assert model.trace_pane == "ledger"
    assert model.trace_selected == 0  # 轨迹台账选择不受影响


def test_a_selects_current_subagent_when_viewing_subagent(fixed_agents) -> None:
    model = _model(label="sa-2")
    reconciler, root, routers, render = _harness(model)

    _press(reconciler, root, model, routers, _event("char", "a"), render)

    assert model.trace_agent_panel is True
    assert model.trace_agent_selected == 2  # sa-2 在固定列表中的索引


def test_agent_panel_navigation_updates_selected_only(fixed_agents) -> None:
    model = _model()
    reconciler, root, routers, render = _harness(model)
    _press(reconciler, root, model, routers, _event("char", "a"), render)

    consumed = _press(reconciler, root, model, routers, _event("char", "j"), render)

    assert consumed is True
    assert model.trace_agent_selected == 1
    assert model.trace_selected == 0, "agent 导航不应改动轨迹台账选择"

    _press(reconciler, root, model, routers, _event("arrow_down"), render)
    assert model.trace_agent_selected == 2

    _press(reconciler, root, model, routers, _event("char", "k"), render)
    assert model.trace_agent_selected == 1


def test_enter_on_subagent_enters_its_trace(fixed_agents) -> None:
    model = _model()
    reconciler, root, routers, render = _harness(model)
    _press(reconciler, root, model, routers, _event("char", "a"), render)
    _press(reconciler, root, model, routers, _event("char", "j"), render)
    assert model.trace_agent_selected == 1

    consumed = _press(
        reconciler, root, model, routers, _event("enter"), render,
    )

    assert consumed is True
    assert model.trace_subagent_label == "agent-1"
    assert model.trace_agent_panel is False
    assert model.trace_selected == -1  # 新轨迹：尾部跟随
    assert model.trace_pane == "ledger"
    assert "agent-1" in model.trace_status_message


def test_enter_on_main_agent_returns_to_main_trace(fixed_agents) -> None:
    model = _model(label="agent-1")
    reconciler, root, routers, render = _harness(model)
    _press(reconciler, root, model, routers, _event("char", "a"), render)
    assert model.trace_agent_selected == 1  # 当前查看 agent-1

    _press(reconciler, root, model, routers, _event("char", "k"), render)
    assert model.trace_agent_selected == 0

    consumed = _press(reconciler, root, model, routers, _event("enter"), render)

    assert consumed is True
    assert model.trace_subagent_label is None
    assert model.trace_agent_panel is False
    assert model.trace_selected == -1


def test_escape_closes_agent_panel_not_trace_view(fixed_agents) -> None:
    model = _model()
    reconciler, root, routers, render = _harness(model)
    _press(reconciler, root, model, routers, _event("char", "a"), render)
    assert model.trace_agent_panel is True

    consumed = _press(
        reconciler, root, model, routers, _event("escape"), render,
    )

    assert consumed is True
    assert model.trace_agent_panel is False
    assert model.trace_open is True, "Esc 只关面板，不应退出轨迹视图"


def test_a_toggles_agent_panel_closed(fixed_agents) -> None:
    model = _model()
    reconciler, root, routers, render = _harness(model)
    _press(reconciler, root, model, routers, _event("char", "a"), render)
    _press(reconciler, root, model, routers, _event("char", "a"), render)

    assert model.trace_agent_panel is False
    assert model.trace_open is True


def test_ctrl_h_closes_agent_panel(fixed_agents) -> None:
    model = _model()
    reconciler, root, routers, render = _harness(model)
    _press(reconciler, root, model, routers, _event("char", "a"), render)
    _press(reconciler, root, model, routers, _event("ctrl_key", "\x08"), render)

    assert model.trace_agent_panel is False
    assert model.trace_open is True


def test_agent_panel_blocks_ledger_commands(fixed_agents) -> None:
    model = _model()
    reconciler, root, routers, render = _harness(model)
    _press(reconciler, root, model, routers, _event("char", "a"), render)

    # x（导出范围循环）/ t（种类过滤）/ i（统计面板）在面板期间被吞掉
    assert _press(
        reconciler, root, model, routers, _event("char", "x"), render,
    ) is True
    assert model.trace_export_scope == "all"
    _press(reconciler, root, model, routers, _event("char", "t"), render)
    assert model.trace_kind_filter == ""
    _press(reconciler, root, model, routers, _event("char", "i"), render)
    assert model.trace_stats_open is False
    assert model.trace_agent_panel is True


def test_agent_panel_inspector_navigation_scrolls_detail(fixed_agents) -> None:
    model = _model(pane="inspector")
    model.trace_agent_panel = True
    model.trace_agent_selected = 0
    reconciler, root, routers, render = _harness(model)

    # h / ← 切回 agent 列表
    consumed = _press(
        reconciler, root, model, routers, _event("char", "h"), render,
    )
    assert consumed is True
    assert model.trace_pane == "ledger"

    # l 切到右栏详情
    _press(reconciler, root, model, routers, _event("char", "l"), render)
    assert model.trace_pane == "inspector"

    # 详情面板外按键（y 复制等）被吞掉，不触发检查器复制状态
    consumed = _press(
        reconciler, root, model, routers, _event("char", "y"), render,
    )
    assert consumed is True
    assert model.trace_agent_panel is True


# ── 渲染辅助与帮助键位表 ──────────────────────────────


def test_agent_row_and_detail_texts() -> None:
    agents = _fixed_agents()
    current = "agent-1"

    row_texts = [
        "".join(run.text for run in trace_agents.agent_row_runs(
            agent, bool(i == 1), 80, current,
        ))
        for i, agent in enumerate(agents)
    ]
    assert "main" in row_texts[0]
    assert "agent-1" in row_texts[1] and "[当前]" in row_texts[1]
    assert "sa-2" in row_texts[2] and "[当前]" not in row_texts[2]
    # 描述信息进入行文本
    assert "分析代码" in row_texts[1]

    detail = trace_agents.agent_detail_rows(agents[1], current, 80)
    detail_text = "\n".join(
        "".join(run.text for run in row) for row in detail
    )
    assert "agent-1" in detail_text
    assert "execute" in detail_text
    assert "分析代码" in detail_text
    assert "Enter 进入" in detail_text
    assert "[当前]" in detail_text


def test_agent_detail_rows_for_agent_without_trace() -> None:
    agents = _fixed_agents()
    detail = trace_agents.agent_detail_rows(agents[2], "", 80)
    text = "\n".join(
        "".join(run.text for run in row) for row in detail
    )
    assert "sa-2" in text
    assert "暂无轨迹数据" in text


def test_help_keymap_includes_agent_panel() -> None:
    from src.presentation_data import trace_keymap

    entries = [entry for entry in trace_keymap() if entry.get("keys") == "a"]
    assert entries, "帮助面板键位表缺少 a（全部 agent 面板）"
    assert "agent" in entries[0].get("desc", "")
