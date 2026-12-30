"""工具 schema 提词（模型可见 description）回归测试。

覆盖：
- 全部内置工具 schema 可构建且 JSON 可序列化；
- 提词长度预算（功能描述 + 参数短语，防止回涨）；
- 每个工具给出 1-2 条单行 JSON 调用示例，示例参数名与 schema 一致；
- 关键调用约定（参数集合、必填项、enum、默认值）不因精简丢失；
- ``user_select`` 的 1 分钟空闲超时与 header 12 字符限制文案保留；
- ``bash_opt`` 的 op 清单在功能描述中给出；
- ``bash_opt`` 每个 op 的用法例 / 反例都渲染进模型可见描述（``OP_GUIDE``）；
- ``bash`` 的「后台任务一定要用 bash_opt 清理」规则与跨工具示例保留。
"""

from __future__ import annotations

import json
import re

from src.tools._bash_opt_schema import OP_GUIDE, build_bash_opt_schema
from src.tools.registry import discover_builtin_tools

#: 当前内置工具数量（新增/删除内置工具时同步更新）
_EXPECTED_TOOL_COUNT = 20

#: 单工具 function.description 字符上限（含 1-2 条调用示例）
_DESC_LIMIT = 550

#: 个别工具的 description 预算（其余工具仍用 :data:`_DESC_LIMIT`）。
#: ``bash_opt`` 需逐 op 给出「用法例 + 反例」（15 个 op），且 GUI 窗口输入
#: op 的用法例统一演示「操作完成后自动返回截图图片」，正文自然更长；这是
#: 模型最容易用错 op 的工具，提词收益高于同等长度的其它描述。
#: 2026-12（用户需求）：`op` 删除改为 `ops` 对象数组（15 个 op 的用法例统一
#: 包进 ops 数组 + 顺序执行 / 失败即停 / results 列表契约说明，约 +280 字符，
#: 当前 2339），预算相应上调（仍为防回涨硬上限）。
#: 2026-12（用户需求）：`ops` 能一起操作强制一起操作（无依赖的多个 op 必须合并
#: 进同一次调用的 ops 数组，约 +140 字符）+ 坐标只接受截图像素整数（语义坐标
#: 拒绝说明与用法例改像素坐标，约 +65 字符），当前 2542，预算同步上调。
#: ``bash`` 需声明「后台任务一定要用 bash_opt 清理」及其跨工具示例（bash 启动
#: → bash_opt wait_all/kill 收尾），比原「转后台后可用 bash_opt 操作」多约 220
#: 字符；这条规则缺失时后台进程会被弃置或用 `kill <pid>` 清理不净。
#: ``blender`` 需逐 op 给出「用法例 + 反例」（4 个 op）并说明 op 语义、
#: 引擎/分辨率/超时与「渲染直接回传图片块」契约；这是模型最容易用错 op
#: （把 bpy 代码丢给 bash、render 后不取图）的工具，提词收益高于同等长度的
#: 其它描述。
#: ``subagent_opt`` 新增 op=send_msg（向指定 id 的 agent 插话，JSON 用户消息
#: 含 from=发送方 id、content=内容，约 +90 字符）；2026-12（用户需求）再补
#: 「send_msg 仅子代理可用」与「wait/wait_all 收到其他子代理消息即读取返回」
#: （约 +70 字符，当前 672）；再补 op=wait_msg（子代理等待收件箱消息、必须
#: 显式正数 timeout，主版/子代理版各 +69/+100 字符，当前 741/577）——op 清单
#: 类工具说明随 op 与行为说明增长，预算相应上调（仍为防回涨硬上限）。
#: 2026-12（用户需求）：``bash_opt`` 新增 ``op=list_app``（枚举已安装 GUI 应用：
#: 用法例 / 反例 + 功能描述说明，约 +207 字符，当前 2749），预算相应上调。
#: 2026-12（用户需求）：``list_app`` 再增 ``app_type`` 类别过滤参数（参数说明 +
#: 功能描述与用法例补充类别清单，约 +180 字符，当前 2929），预算相应上调。
#: 2026-12（用户需求）：类别名改用英文标识（browser/editor/... 11 个英文名
#: 替换中文短名，约 +121 字符，当前 3050），预算相应上调。
#: 2026-12（用户需求）：``bash`` 结果 JSON 新增 ``duration_ms``（命令运行
#: 时长，毫秒）说明，预算相应上调（仍为防回涨硬上限）。
_DESC_LIMITS = {"bash": 880, "bash_opt": 3100, "blender": 900, "subagent_opt": 800}

#: 全部工具 function.description 总字符上限（示例化后留余量）。
#: 2026-10-24（用户需求）：文件 / 目录类工具统一补「不得用 bash 替代」正反例，
#: 每处约 +40~55 字符，预算相应上调（仍作为防回涨硬上限）。
#: 2026-10-25（用户需求）：``bash`` 补「后台任务一定要用 bash_opt 清理」契约
#: 与示例（+226 字符），总预算同步上调。
#: 2026-12-25（用户需求）：新增 ``blender`` 工具（op 指南 + 示例，约 +761 字符），
#: 总预算同步上调（7309 + 761 = 8070，留余量取 8200）。
#: 2026-12（用户需求）：``subagent_opt`` 新增 ``op=send_msg`` 说明（约 +90 字符），
#: 总预算同步上调（8321，留余量取 8400）；再补 send_msg 仅子代理可用 /
#: wait·wait_all 读取子代理消息说明（约 +70 字符，当前合计 8391）；再补
#: op=wait_msg 说明（合计 8460，总预算同步上调到 8500，留余量）。
#: 2026-12（用户需求）：``bash_opt`` 的 ``op`` 改为 ``ops`` 对象数组（用法例
#: 与结果契约说明 +279 字符，合计 8760），总预算同步上调到 8900（留余量）。
#: 2026-12（用户需求）：``bash_opt`` 再补「ops 能一起操作强制一起操作」与
#: 「坐标只接受截图像素整数」（+203 字符，合计 8963），总预算同步上调到
#: 9200（留余量）。
#: 2026-12（用户需求）：``bash_opt`` 新增 ``op=list_app``（+207 字符，合计
#: 9170），总预算同步上调到 9400（留余量）。
#: 2026-12（用户需求）：``list_app`` 再增 ``app_type`` 类别过滤参数（+180 字符，
#: 合计 9350），总预算同步上调到 9600（留余量）。
#: 2026-12（用户需求）：类别名改用英文标识（+121 字符，合计 9471），总预算
#: 同步上调到 9700（留余量）。
_TOTAL_DESC_LIMIT = 9700

#: 参数 description 字符上限（功能短语 + 默认值/边界/示例值）
_PARAM_DESC_LIMIT = 80


def _schemas():
    return {name: cls.to_tool_schema() for name, cls in discover_builtin_tools().items()}


def _param_props(schema):
    return schema["function"]["parameters"]["properties"]


def test_all_builtin_tool_schemas_build() -> None:
    schemas = _schemas()
    assert len(schemas) == _EXPECTED_TOOL_COUNT
    for name, schema in schemas.items():
        assert schema["type"] == "function"
        function = schema["function"]
        assert function["name"] == name
        assert function["description"].strip()
        assert function["parameters"]["type"] == "object"
        json.dumps(schema, ensure_ascii=False)


def test_description_length_budget() -> None:
    schemas = _schemas()
    total = 0
    for name, schema in schemas.items():
        length = len(schema["function"]["description"])
        limit = _DESC_LIMITS.get(name, _DESC_LIMIT)
        assert length <= limit, f"{name} 功能描述过长: {length} > {limit}"
        total += length
        for param, spec in _param_props(schema).items():
            desc = spec.get("description", "")
            assert len(desc) <= _PARAM_DESC_LIMIT, f"{name}.{param} 参数描述过长: {desc!r}"
    assert total <= _TOTAL_DESC_LIMIT, f"功能描述总长 {total} 超预算"


def test_every_tool_description_has_example() -> None:
    """每个工具 1-2 条单行 JSON 示例，且示例参数名存在于 schema。"""
    schemas = _schemas()
    for name, schema in schemas.items():
        function = schema["function"]
        description = function["description"]
        count = description.count('({"')
        assert 1 <= count <= 2, f"{name} 示例数量异常: {count}"
        assert "例：" in description, f"{name} 缺少「例：」引导"
        props = set(function["parameters"]["properties"])
        # 示例内嵌对象（如 user_select.options[]）允许出现被嵌套对象的键
        allowed = props | {"label", "description"}
        if name == "bash_opt":
            # GUI 流程示例跨工具：先用 bash(timeout=-1) 启动程序，再操作 GUI。
            allowed |= {"command"}
            # ops 数组元素内的 op 与 op 参数（描述中的示例会出现）
            allowed |= set(
                function["parameters"]["properties"]["ops"]["items"]["properties"]
            )
        if name == "bash":
            # 后台任务清理示例跨工具：bash 启动取得 task_id，再用 bash_opt
            # 的 op=wait_all / op=kill 收尾（见「一定要用 bash_opt 清理」契约）。
            allowed |= {"task_id", "op"}
        keys = set(re.findall(r'"([a-z_]+)"\s*:', description))
        assert keys <= allowed, f"{name} 示例含未知参数: {sorted(keys - allowed)}"


def test_key_parameter_contracts() -> None:
    schemas = _schemas()

    read = schemas["read"]["function"]["parameters"]
    assert read["required"] == ["file_path"]
    assert set(read["properties"]) == {
        "file_path", "start_line", "end_line", "show_line_numbers",
    }

    edit = schemas["edit"]["function"]["parameters"]
    assert edit["required"] == ["file_path", "old_string", "new_string"]
    assert {"replace_all", "use_regex", "regex_flags"} <= set(edit["properties"])

    recursive = schemas["rm"]["function"]["parameters"]["properties"]["recursive"]
    assert recursive["default"] is False

    glob = schemas["glob"]["function"]["parameters"]["properties"]
    assert "depth" not in glob
    assert glob["type"]["enum"] == ["file", "dir"]

    subagent_type = schemas["subagent"]["function"]["parameters"]["properties"]["type"]
    assert subagent_type["enum"] == ["map", "review", "plan", "execute"]

    user_select = schemas["user_select"]["function"]["parameters"]
    assert user_select["required"] == ["title", "options"]
    assert "1 分钟没有任何操作" in schemas["user_select"]["function"]["description"]
    # ★ 2026-10-23（用户需求）：说明并入 options，删除 option_descriptions。
    props = user_select["properties"]
    assert "option_descriptions" not in props
    options_item = props["options"]["items"]
    assert options_item["type"] == "object"
    assert options_item["required"] == ["label"]
    assert "description" in options_item["properties"]


def test_bash_opt_schema_keeps_ops_and_op_list() -> None:
    """op 参数删除改为 ops 对象数组；GUI 能力只保留光标 / 截图 / 键盘输入。"""
    schema = build_bash_opt_schema()
    function = schema["function"]
    params = function["parameters"]
    assert params["required"] == ["ops"]

    props = params["properties"]
    assert "op" not in props
    assert set(props) == {"task_id", "ops", "timeout", "max_lines"}
    ops = props["ops"]
    assert ops["type"] == "array"
    assert ops["items"]["required"] == ["op"]
    item_props = ops["items"]["properties"]
    for key in ("op", "task_id", "timeout", "max_lines", "text", "newline",
                "encoding", "key", "window", "crop", "screen", "x", "y",
                "button", "count", "direction", "amount",
                "from_x", "from_y", "to_x", "to_y"):
        assert key in item_props
    # 已移除的 GUI 能力 / 调参项不得再暴露参数（path 已移除：截图不保存文件）
    for key in ("allow_hidden", "actions", "element", "window_action",
                "clipboard_action", "template", "query", "macro", "times",
                "wait_for", "diff", "tolerance", "color", "boxes",
                "grid", "shot", "settle", "hold", "interval", "dwell",
                "duration", "steps", "method", "phase", "repeat",
                "relative_event", "hold_keys", "keys", "buttons",
                "dx", "dy", "modifiers", "path"):
        assert key not in item_props

    enum = item_props["op"]["enum"]
    for op in (
        "read", "wait_all", "kill", "stdin", "close_stdin", "keys", "screenshot",
        "release", "click", "move", "hover", "drag", "scroll", "key", "type",
    ):
        assert op in enum
    # 已清理的 GUI op 不得再出现
    for op in ("windows", "window", "elements", "wait_window", "clipboard",
               "locate", "pixel", "annotate", "record", "replay", "sequence"):
        assert op not in enum

    # op 说明收敛为一句，op 清单放在功能描述中
    assert item_props["op"]["description"].startswith("要执行的操作")
    assert "见功能描述" in item_props["op"]["description"]
    description = function["description"]
    for op in ("read", "wait_all", "kill", "release", "click", "type"):
        assert op in description
    # 新契约：ops 数组顺序执行、失败即停、结果统一包在 results 列表里
    assert "ops" in description and "results" in description
    assert "失败即停" in description
    # 2026-12（用户需求）：ops 能一起操作强制一起操作；坐标只接受像素整数
    assert "ops 能一起操作强制一起操作" in description
    assert "同一次调用" in description and "禁止拆成多次" in description
    assert "只接受截图像素整数" in description
    assert "语义坐标" in description and "拒绝" in description

    json.dumps(schema, ensure_ascii=False)


def test_bash_opt_op_guide_has_usage_and_counterexample_per_op() -> None:
    """每个 op 都要有可照抄的用法例与一条反例，并真正渲染进模型可见描述。"""
    schema = build_bash_opt_schema()
    function = schema["function"]
    enum = function["parameters"]["properties"]["ops"]["items"]["properties"]["op"]["enum"]
    description = function["description"]

    # 顺序与 op 枚举一致（模型按同一顺序阅读），且不遗漏任何 op
    assert list(OP_GUIDE) == list(enum)
    for op, guide in OP_GUIDE.items():
        assert guide["usage"].strip(), f"{op} 缺少用法例"
        assert guide["counter"].strip(), f"{op} 缺少反例"
        # 用法例必须是可直接照抄的 JSON 调用（含 op 自身）
        assert guide["usage"].lstrip().startswith("{"), f"{op} 用法例不是 JSON 调用"
        assert f'"op":"{op}"' in guide["usage"], f"{op} 用法例未包含自身 op"
        assert f"{op}：✓ {guide['usage']}；✗ {guide['counter']}" in description, op
    # 每个 op 恰好一行（标题里的「反例（✗）」不计入）
    assert description.count("；✗ ") == len(OP_GUIDE)


def test_bash_opt_gui_input_ops_document_auto_screenshot() -> None:
    """截图直接返回图片（不保存文件）；GUI 输入 op 操作后自动截图。"""
    schema = build_bash_opt_schema()
    description = schema["function"]["description"]
    assert "自动截图" in description
    assert "不保存文件" in description

    for op in ("click", "move", "hover", "drag", "scroll", "key", "type"):
        usage = OP_GUIDE[op]["usage"]
        assert "path" not in usage, f"{op} 用法例不应再带 path"
        assert "截图" in usage, f"{op} 用法例未说明自动截图"
    assert "path" not in OP_GUIDE["screenshot"]["usage"]
    assert "返回图片" in OP_GUIDE["screenshot"]["usage"]


def test_tool_selection_guidance_present() -> None:
    """每个工具提词都要给出「何时用 / 不要用什么替代」的可执行指引。"""
    schemas = _schemas()

    # 文件读写：禁止 shell 替代内部工具（本项目的核心纪律）
    read_desc = schemas["read"]["function"]["description"]
    assert "禁止用 bash cat/sed/head" in read_desc
    # 首次读取须读完整文件；日志等大文件为例外（允许行号分段）
    assert "首次读取必须读完整文件" in read_desc
    assert "日志" in read_desc and ".log" in read_desc
    assert "分段" in read_desc
    assert "局部修改一律用本工具" in schemas["edit"]["function"]["description"]
    assert "局部修改用 edit" in schemas["write"]["function"]["description"]
    assert "禁止用 bash 读写或搜索文件" in schemas["bash"]["function"]["description"]
    assert "不得用 bash grep 替代" in schemas["grep"]["function"]["description"]
    assert "不得用 bash find/ls 替代" in schemas["glob"]["function"]["description"]
    assert "递归查找文件用 glob" in schemas["ls"]["function"]["description"]

    # 2026-10-24（用户需求）：文件 / 目录类工具提词统一声明「不得用 bash 替代」，
    # 并各给一条可照抄的正反例（✗ shell 命令 ↦ ✓ 内部工具）。
    for name in ("cp", "mv", "mkdir", "write", "edit", "rm", "ls"):
        desc = schemas[name]["function"]["description"]
        assert "不得用 bash 替代" in desc, name
        assert "✗ bash" in desc and "↦ ✓" in desc, name
    for name in ("grep", "glob", "read_image"):
        desc = schemas[name]["function"]["description"]
        assert "✗ bash" in desc and f"↦ ✓ {name}" in desc, name

    # 读图：不能用 shell 解析图片（本项目红线）
    assert "禁止用 bash base64/xxd/file 读图" in schemas["read_image"]["function"]["description"]

    # 破坏性/可撤销语义必须对模型可见
    for name in ("cp", "mv", "rm", "mkdir", "write"):
        assert "沙盒" in schemas[name]["function"]["description"], name

    # 后台任务：read 为增量读取、wait_all 任一完成即返回所有且任务继续运行
    bash_opt_desc = schemas["bash_opt"]["function"]["description"]
    assert "增量读取" in bash_opt_desc
    assert "任务继续运行" in bash_opt_desc
    assert "wait_all" in bash_opt_desc
    assert "duration_ms" in bash_opt_desc
    # 2026-10-25（用户需求）：bash 提词必须要求「后台任务一定要用 bash_opt
    # 清理」（wait_all 收尾 / kill 终止），并明确不得用 bash 跑 kill/taskkill。
    bash_desc = schemas["bash"]["function"]["description"]
    assert "一定要用" in bash_desc and "bash_opt 清理" in bash_desc
    assert "op=wait_all" in bash_desc and "op=kill" in bash_desc
    assert "kill/taskkill" in bash_desc
    assert "弃之不管" in bash_desc
    # GUI 流程示例：bash 后台启动程序 → bash_opt 截图 / 键鼠操作 → wait_all 或 kill
    assert "GUI 流程例" in bash_opt_desc
    assert '"timeout": -1' in bash_opt_desc
    assert "click/type" in bash_opt_desc
    assert "wait_all 或 kill" in bash_opt_desc

    # 子代理：prompt 自包含、kill 级联取消
    assert "自包含" in schemas["subagent"]["function"]["description"]
    assert "级联取消" in schemas["subagent_opt"]["function"]["description"]

    # 联网工具分工、技能加载约束、user_select 使用场景
    assert "web_search" in schemas["web_fetch"]["function"]["description"]
    assert "web_fetch" in schemas["web_search"]["function"]["description"]
    assert "auto_load" in schemas["skill"]["function"]["description"]
    assert "互斥方向选择" in schemas["user_select"]["function"]["description"]


def test_bash_opt_param_guide() -> None:
    """bash_opt 的关键参数要说明取值形态与默认值（而非只给一个名词）。"""
    props = _schemas()["bash_opt"]["function"]["parameters"]["properties"]
    item_props = props["ops"]["items"]["properties"]

    assert "#N" in item_props["window"]["description"]
    # 2026-12（用户需求）：坐标只接受截图像素整数，语义坐标明确不接受
    x_desc = item_props["x"]["description"]
    y_desc = item_props["y"]["description"]
    assert "像素整数" in x_desc
    assert "不接受" in x_desc and "center" in x_desc and "50%" in x_desc
    assert "像素整数" in y_desc
    assert "不接受" in y_desc and "top" in y_desc and "50%" in y_desc
    assert "像素整数" in item_props["from_x"]["description"]
    assert "像素整数" in item_props["to_y"]["description"]
    assert "x,y,width,height" in item_props["crop"]["description"]
    assert "true" in item_props["screen"]["description"]
    assert "双击" in item_props["count"]["description"]
    assert "left" in item_props["button"]["description"]
    assert "up" in item_props["direction"]["description"]


def test_key_function_contracts_after_trimming() -> None:
    schemas = _schemas()

    bash_desc = schemas["bash"]["function"]["description"]
    assert "returncode" in bash_desc
    assert "duration_ms" in bash_desc
    assert "task_id" in bash_desc
    assert "60 秒" in bash_desc
    # timeout 参数（前台等待秒数，默认 60 秒；到时自动转后台）在 schema 中声明
    assert "timeout" in bash_desc
    timeout_prop = _param_props(schemas["bash"])["timeout"]
    assert timeout_prop["type"] == "number"
    assert timeout_prop["default"] == 60
    assert "60 秒" in timeout_prop["description"]

    assert "文件:行号:内容" in schemas["grep"]["function"]["description"]
    assert "image" in schemas["read_image"]["function"]["description"]
    assert "URL" in schemas["web_fetch"]["function"]["description"]

    user_select = schemas["user_select"]
    assert "1 分钟没有任何操作" in user_select["function"]["description"]
    # 未回答（answered=false）与用户取消语义必须对模型可见。
    assert "answered=false" in user_select["function"]["description"]
    assert "未答复" in user_select["function"]["description"]
    header = user_select["function"]["parameters"]["properties"]["header"]
    assert "12" in header["description"]

    assert "read" in schemas["subagent_opt"]["function"]["description"]
    assert "type" in schemas["subagent"]["function"]["description"]
