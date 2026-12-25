"""blender 工具 JSON Schema — 纯数据定义（与执行逻辑分离）。

``blender.py`` 只保留工具执行逻辑，``to_tool_schema`` 退化为一行委托。
本模块无副作用，可被测试直接导入。

``blender`` 通过无头 Blender（``blender --background --python``）执行 bpy 场景
操作，op 分派：

- ``exec``：执行 ``code_file`` 指向的 bpy 脚本文件（**只接受文件路径**，不接受
  内联代码）并返回 stdout / stderr / returncode；
- ``render``：渲染 PNG（可指定 engine / resolution / frame / camera）并把渲染
  图片作为图片块回传（模型支持多模态时）；
- ``info``：返回场景摘要 JSON（对象 / 材质 / 相机 / 帧范围 / 渲染设置）；
- ``save``：保存 ``.blend`` 到 ``output``。

与 ``bash_opt`` 一样，每个 op 在 :data:`OP_GUIDE` 给出「用法例 + 反例」，由
:func:`_render_op_guide` 渲染进模型可见的 ``function.description``。
"""

from __future__ import annotations

from typing import Any

#: op 枚举（顺序即 schema enum 顺序）
BLENDER_OPS: tuple = ("exec", "render", "info", "save")

#: render 可选的渲染引擎（Blender 的 scene.render.engine 取值）
BLENDER_ENGINES: tuple = ("BLENDER_EEVEE", "CYCLES", "BLENDER_WORKBENCH")

#: 每个 op 的用法例（``usage``，可直接照抄的调用）与反例（``counter``）。
#: usage 不写 ``blender(`` 前缀：与 ``bash_opt`` 的 ``OP_GUIDE`` 同一约定，
#: 保持「(``{"``」只出现在主描述里的 1-2 条跨工具示例中。
OP_GUIDE: dict[str, dict[str, str]] = {
    "exec": {
        "usage": '{"op":"exec","code_file":"scripts/build_scene.py"}',
        "counter": "内联传 bpy 代码（只收文件路径，先 write 脚本）；改动无 output 不保存",
    },
    "render": {
        "usage": '{"op":"render","output":"out.png","engine":"BLENDER_EEVEE"}',
        "counter": "渲染后不取图（render 成功直接回传图片块）",
    },
    "info": {
        "usage": '{"op":"info","blend":"scene.blend"}',
        "counter": "用 exec 手工 print 场景信息（info 已给对象/材质/相机）",
    },
    "save": {
        "usage": '{"op":"save","output":"scene.blend"}',
        "counter": "在 exec 里手工 save_as_mainfile（用 op=save）",
    },
}


def _render_op_guide() -> str:
    """把 :data:`OP_GUIDE` 渲染为模型可见的「用法例 / 反例」清单。"""
    lines = ["", "每 op 用法例（✓）/ 反例（✗）："]
    for op in BLENDER_OPS:
        guide = OP_GUIDE[op]
        lines.append(f"{op}：✓ {guide['usage']}；✗ {guide['counter']}")
    return "\n".join(lines)


def build_blender_schema() -> dict[str, Any]:
    """构建 blender 的 OpenAI function schema（每次调用返回全新 dict）。"""
    return {
        "type": "function",
        "function": {
            "name": "blender",
            "description": (
                "无头运行 Blender（每次调用是独立进程，改动不跨调用保留）执行 bpy 场景操作。"
                "op：exec=执行 code_file 指向的 bpy 脚本文件（只收文件路径；给 output 则存 .blend）；"
                "render=渲染 PNG 并回传图片（需 output；渲染线程限制为 CPU 核心数-2，Cycles 自动启用可用 GPU、无则 CPU）；"
                "info=场景摘要 JSON；save=保存 .blend（需 output）。"
                "blend=输入 .blend（缺省新建）；engine=BLENDER_EEVEE/CYCLES/"
                "BLENDER_WORKBENCH；resolution=WxH；frame/camera 可选；timeout 默认 120。"
                '例：blender({"op":"exec","blend":"scene.blend",'
                '"code_file":"scripts/build_scene.py"})'
                + _render_op_guide()
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "op": {
                        "type": "string",
                        "enum": list(BLENDER_OPS),
                        "description": "要执行的操作（见功能描述）",
                    },
                    "code_file": {
                        "type": "string",
                        "description": "op=exec 的 bpy 脚本文件路径（.py；相对路径 / ~ 均可）",
                    },
                    "blend": {
                        "type": "string",
                        "description": "输入 .blend 路径（可省，缺省新建默认场景）",
                    },
                    "output": {
                        "type": "string",
                        "description": "输出路径（render 的 PNG / save 的 .blend）",
                    },
                    "engine": {
                        "type": "string",
                        "enum": list(BLENDER_ENGINES),
                        "description": "render 渲染引擎（可省，沿用场景设置）",
                    },
                    "resolution": {
                        "type": "string",
                        "description": "render 分辨率 WxH（如 640x480；可省）",
                    },
                    "frame": {
                        "type": "integer",
                        "description": "render 渲染帧号（可省）",
                    },
                    "camera": {
                        "type": "string",
                        "description": "render 使用的相机对象名（可省）",
                    },
                    "timeout": {
                        "type": "number",
                        "description": "超时秒数（默认 120，上限 600）",
                    },
                },
                "required": ["op"],
            },
        },
    }


__all__ = [
    "BLENDER_OPS",
    "BLENDER_ENGINES",
    "OP_GUIDE",
    "build_blender_schema",
]
