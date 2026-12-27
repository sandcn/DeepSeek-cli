"""trace_agents — 轨迹视图「全部 agent」面板数据与渲染。

用户需求（2026-12-27）：轨迹 Trace 按 ``a`` 在左边显示所有 agent，并且
回车进入对应的 agent。

数据源（与 ``subagent_opt op=list`` / 轨迹视图 subagent 槽位同一口径）：
  - 主代理：``label=""``（恒在首位；进入即 ``trace_subagent_label=None``
    显示主轨迹）；
  - 活跃 / 最近完成的 Agent：``base_agent.list_active_agents()``（主代理 +
    运行中 SubAgent + 已完成 SubAgent 有界快照，``task_id`` 为自有标识
    ``main`` / ``agent-N`` / ``sa-xxx``）；
  - 子代理面板 store + 轨迹存档（``SubAgentPanelController._agents`` /
    ``_trace_archive``）：覆盖无活动实例的历史恢复槽位（``/load``）与测试
    场景；按 label 去重，槽位状态/描述优先（比完成快照更新）。

每个条目是 dict（供 ``trace_view`` 渲染与 handler Enter 进入）：
  label / name / agent_type / description / status（归一化到
  running/done/fail/error，与 ``TRACE_STATUS`` 一致）/ has_trace /
  messages / tools。

依赖约束：仅依赖标准库、ink 公共层与 presentation_data（懒加载 core /
subagent 控制器，避免循环依赖）。
"""

from __future__ import annotations

from src.tui.core.style import Style
from src.tui.ink import TEXT, StyledRun, h
from src.tui.ink.helpers import truncate_runs, wrap_runs_by_width

from .trace_ledger import _status_fg, _status_icon
from .trace_styles import (
    _S_DIM,
    _S_HINT,
    _S_SECTION,
    _S_SEL_BG,
    _S_SEL_MARK,
    _S_STATS_LABEL,
    _S_STATS_VALUE,
    _S_TEXT,
)

#: 详情面板小节标题前缀（与 trace_view._SECTION_PREFIX 同形，独立定义避免
#: 反向依赖 trace_view）
_SECTION_PREFIX = "\u25b8 "  # ▸

#: 状态归一化（list_active_agents 的 completed/failed/cancelled 与轨迹槽位
#: 的 running/done/fail/error 合并为 TRACE_STATUS 支持的四种状态）。
_STATUS_ALIASES = {
    "running": "running",
    "completed": "done",
    "done": "done",
    "finished": "done",
    "failed": "fail",
    "fail": "fail",
    "error": "error",
    "cancelled": "fail",
    "canceled": "fail",
}

#: 状态显示文本（详情面板）
_STATUS_TEXT = {
    "running": "运行中",
    "done": "完成",
    "fail": "失败",
    "error": "错误",
}


def _norm_status(raw, default: str = "running") -> str:
    """状态归一化到 running / done / fail / error（未知回退 default）。"""
    key = str(raw or "").strip().lower()
    return _STATUS_ALIASES.get(key, default)


def _subagent_slots() -> tuple:
    """读取子代理面板 store + 轨迹存档槽位。

    Returns:
        (labels, slots)：labels 为遍历顺序（复用 ``trace._subagent_label_order``
        ——与主轨迹 subagent 记录顺序单一实现），slots 为 label → 槽位映射。
        控制器不存在/未装配时返回空。
    """
    try:
        from src.tui.app.trace import _subagent_label_order
        from src.tui.subagent import SubAgentPanelController
        controller = SubAgentPanelController.get_default()
        store = getattr(controller, "_store", None)
        if store is None:
            return [], {}
        with store._state_lock:
            order = list(getattr(store, "_order", None) or [])
            agents = dict(getattr(store, "_agents", None) or {})
            archive = dict(getattr(controller, "_trace_archive", None) or {})
        labels = _subagent_label_order(order, archive)
        slots = {}
        for label in labels:
            slot = agents.get(label) or archive.get(label)
            if slot is not None:
                slots[label] = slot
        return labels, slots
    except Exception:
        return [], {}


def _apply_slot(entry: dict, slot) -> None:
    """合并子代理槽位信息（状态/描述/类型/轨迹体量）。"""
    entry["has_trace"] = True
    messages = getattr(slot, "messages", None) or []
    try:
        entry["messages"] = len(messages)
    except TypeError:
        entry["messages"] = 0
    try:
        entry["tools"] = len(getattr(slot, "tool_history", None) or [])
    except TypeError:
        entry["tools"] = 0
    if not entry.get("description"):
        entry["description"] = str(getattr(slot, "description", "") or "").strip()
    if not entry.get("agent_type"):
        entry["agent_type"] = str(getattr(slot, "agent_type", "") or "").strip()
    slot_status = getattr(slot, "status", "") or ""
    if slot_status:
        entry["status"] = _norm_status(slot_status, entry.get("status", "running"))


def _main_entry(description: str = "", status: str = "running") -> dict:
    """主代理条目（label 空串——进入主轨迹；恒在 list 首位）。"""
    return {
        "label": "",
        "name": "main",
        "agent_type": "main",
        "description": description or "主代理",
        "status": _norm_status(status, "running"),
        "has_trace": True,
        "messages": 0,
        "tools": 0,
    }


def build_trace_agents() -> list[dict]:
    """构建「所有 agent」列表（主代理 + 全部子代理；去重、主代理在前）。

    Returns:
        list[dict]：每项含 label（""=主代理）/ name / agent_type /
        description / status / has_trace / messages / tools。
    """
    entries: list[dict] = []
    seen: set[str] = set()
    labels, slots = _subagent_slots()

    # ── 1. 活跃 / 最近完成 Agent（与 subagent_opt op=list 同一数据源） ──
    try:
        from src.core.base_agent import list_active_agents
        active = list_active_agents()
    except Exception:
        active = []
    for item in active or []:
        if not isinstance(item, dict):
            continue
        task_id = str(item.get("task_id") or "").strip()
        if not task_id or task_id in seen:
            continue
        seen.add(task_id)
        agent_type = str(item.get("agent_type") or "").strip()
        is_main = (task_id == "main") or agent_type.lower() == "main"
        if is_main:
            entry = _main_entry(
                str(item.get("description") or "").strip(),
                str(item.get("status") or "running"),
            )
        else:
            entry = {
                "label": task_id,
                "name": task_id,
                "agent_type": agent_type,
                "description": str(item.get("description") or "").strip(),
                "status": _norm_status(item.get("status"), "running"),
                "has_trace": False,
                "messages": 0,
                "tools": 0,
            }
            slot = slots.get(task_id)
            if slot is not None:
                _apply_slot(entry, slot)
        entries.append(entry)

    # 主代理恒在首位（无活跃主代理条目时补默认条目）
    if not any(entry["label"] == "" for entry in entries):
        entries.insert(0, _main_entry())
    else:
        # 保证主代理在索引 0（活跃表异常顺序兜底）
        for i, entry in enumerate(entries):
            if entry["label"] == "" and i != 0:
                entries.insert(0, entries.pop(i))
                break

    # ── 2. 子代理 store / 轨迹存档中未出现在活跃表的槽位（历史恢复/测试） ──
    for label in labels:
        if not label or label in seen:
            continue
        seen.add(label)
        slot = slots.get(label)
        if slot is None:
            continue
        entry = {
            "label": label,
            "name": label,
            "agent_type": str(getattr(slot, "agent_type", "") or "").strip(),
            "description": str(getattr(slot, "description", "") or "").strip(),
            "status": _norm_status(getattr(slot, "status", "") or "running"),
            "has_trace": False,
            "messages": 0,
            "tools": 0,
        }
        _apply_slot(entry, slot)
        entries.append(entry)
    return entries


def trace_agents_deps() -> tuple:
    """agent 列表 use_memo 依赖（展平原子值列表）。"""
    fp: list = []
    for entry in build_trace_agents():
        fp.extend((
            entry.get("label", ""),
            entry.get("name", ""),
            entry.get("agent_type", ""),
            entry.get("description", ""),
            entry.get("status", ""),
            1 if entry.get("has_trace") else 0,
            int(entry.get("messages", 0) or 0),
            int(entry.get("tools", 0) or 0),
        ))
    return tuple(fp)


def agent_detail_deps(agent, current_label: str = "", width: int = 80) -> tuple:
    """右栏选中 agent 详情 use_memo 依赖（展平原子值）。"""
    agent = agent or {}
    return (
        str(agent.get("label") or ""),
        str(agent.get("name") or ""),
        str(agent.get("agent_type") or ""),
        str(agent.get("description") or ""),
        str(agent.get("status") or ""),
        1 if agent.get("has_trace") else 0,
        int(agent.get("messages", 0) or 0),
        int(agent.get("tools", 0) or 0),
        str(current_label or ""),
        int(width),
    )


def agent_row_runs(agent, sel: bool, left_w: int,
                   current_label: str = "") -> list:
    """左栏 agent 行 runs（选中 ▶ 高亮 + 状态图标 + 名称/类型/描述 + [当前]）。

    Args:
        agent: ``build_trace_agents`` 条目 dict。
        sel: 是否选中行（整行背景高亮）。
        left_w: 左栏宽（<=0 不截断）。
        current_label: 当前正在查看的 agent label（"" = 主代理）——命中追加
            ``[当前]`` 标记。
    """
    agent = agent or {}
    label = str(agent.get("label") or "")
    name = str(agent.get("name") or label or "main")
    agent_type = str(agent.get("agent_type") or "")
    description = str(agent.get("description") or "")
    status = str(agent.get("status") or "")
    runs: list = [
        StyledRun("\u25b6 " if sel else "  ", _S_SEL_MARK if sel else None),
        StyledRun(f"{_status_icon(status)} ", Style(fg=_status_fg(status))),
        StyledRun(name, _S_TEXT),
    ]
    if agent_type and not (agent_type == "main" and name == "main"):
        runs.append(StyledRun(f" \u00b7 {agent_type}", _S_DIM))
    if description:
        runs.append(StyledRun(f" \u00b7 {description}", _S_DIM))
    if label == (current_label or ""):
        runs.append(StyledRun("  [\u5f53\u524d]", _S_SEL_MARK))
    if sel:
        runs = [
            StyledRun(r.text, (r.style or Style()).merge(_S_SEL_BG))
            for r in runs
        ]
    if left_w > 0:
        runs = truncate_runs(runs, left_w)
    return runs


def agent_list_renderer(agents, left_w: int, current_label: str = ""):
    """左栏 agent 列表 ListView ``renderItem``（三参签名）。"""
    def render_item(agent, idx, is_sel):
        return h(TEXT, {
            "key": f"tagent-{idx}",
            "styled": agent_row_runs(
                agent, bool(is_sel), left_w, current_label,
            ),
            "height": 1,
        })
    return render_item


def agent_detail_rows(agent, current_label: str = "", width: int = 80) -> list:
    """右栏选中 agent 详情面板全量内容行（滚动窗口数据源）。

    Returns:
        ``list[list[StyledRun]]``（与检查器/统计面板同一行模型）。
    """
    width = max(1, int(width or 1))
    agent = agent or {}
    label = str(agent.get("label") or "")
    name = str(agent.get("name") or label or "main")
    agent_type = str(agent.get("agent_type") or "")
    status = str(agent.get("status") or "")
    description = str(agent.get("description") or "")
    is_current = label == (current_label or "")

    rows: list = [[StyledRun(f"{_SECTION_PREFIX}Agent", _S_SECTION)]]
    name_runs = [
        StyledRun("\u540d\u79f0 ", _S_STATS_LABEL),
        StyledRun(name, _S_STATS_VALUE),
    ]
    if is_current:
        name_runs.append(StyledRun("  [\u5f53\u524d]", _S_SEL_MARK))
    rows.append(name_runs)
    if agent_type:
        rows.append([
            StyledRun("\u7c7b\u578b ", _S_STATS_LABEL),
            StyledRun(agent_type, _S_STATS_VALUE),
        ])
    rows.append([
        StyledRun("\u72b6\u6001 ", _S_STATS_LABEL),
        StyledRun(f"{_status_icon(status)} ", Style(fg=_status_fg(status))),
        StyledRun(_STATUS_TEXT.get(status, status or "\u672a\u77e5"), _S_STATS_VALUE),
    ])
    if description:
        wrapped = wrap_runs_by_width(
            [StyledRun(description, _S_STATS_VALUE)], max(1, width - 3),
        )
        for i, line in enumerate(wrapped):
            seg_runs = list(getattr(line, "runs", None) or [])
            prefix = "\u63cf\u8ff0 " if i == 0 else "   "
            rows.append([StyledRun(prefix, _S_STATS_LABEL), *seg_runs])
    if not label:
        trace_text = "\u4e3b\u4ee3\u7406\u8f68\u8ff9"
    elif agent.get("has_trace"):
        trace_text = (
            f"\u5b50\u4ee3\u7406\u8f68\u8ff9\uff08"
            f"{int(agent.get('messages', 0) or 0)} \u6761\u6d88\u606f \u00b7 "
            f"{int(agent.get('tools', 0) or 0)} \u6b21\u5de5\u5177\uff09"
        )
    else:
        trace_text = "\u6682\u65e0\u8f68\u8ff9\u6570\u636e\uff08\u672a\u627e\u5230\u8be5 subagent \u4f1a\u8bdd\uff09"
    rows.append([
        StyledRun("\u8f68\u8ff9 ", _S_STATS_LABEL),
        StyledRun(trace_text, _S_STATS_VALUE),
    ])
    rows.append([
        StyledRun("\u64cd\u4f5c ", _S_STATS_LABEL),
        StyledRun(
            "Enter \u8fdb\u5165\u8be5 agent \u00b7 \u2191\u2193 \u9009\u62e9 \u00b7 "
            "a / Esc \u8fd4\u56de\u53f0\u8d26",
            _S_HINT,
        ),
    ])
    # 行宽截断（行级 diff 宽度不变量；空行以空格占位保持高度）
    out: list = []
    for row in rows:
        cleaned = [r for r in row if r.text]
        if not cleaned:
            cleaned = [StyledRun(" ", None)]
        out.append(truncate_runs(cleaned, width))
    return out


__all__ = [
    "build_trace_agents",
    "trace_agents_deps",
    "agent_detail_deps",
    "agent_row_runs",
    "agent_list_renderer",
    "agent_detail_rows",
]
