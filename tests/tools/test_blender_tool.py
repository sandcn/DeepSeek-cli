"""blender 工具（无头 bpy 执行）回归测试。

覆盖：
- schema 结构（op 枚举 / 必填项 / 引擎枚举 / 参数集合）；
- 每个 op 的用法例 / 反例都渲染进模型可见描述（``OP_GUIDE``）；
- 命令构建（``--factory-startup`` / ``--python-exit-code 1`` / ``--`` 传 payload）；
- 哨兵结果解析、输出截断、timeout / resolution 规范化；
- Cygwin 路径转换（cygpath 优先、回退盘符映射）；
- Blender 可执行文件定位优先级（配置 > 环境变量 > PATH > 常见目录）；
- ``op=exec`` 的代码输入**只接受文件路径**（``code_file``）：脚本文件内容被读入
  后传给 Blender；schema 不再暴露内联 ``code`` 参数；文件不存在 / 不是普通
  文件 / 非 UTF-8 时返回可读错误；
- 端到端执行（用假 ``blender`` 脚本模拟）：exec / render（图片块回传）/
  失败 / 超时 / 未找到可执行文件；
- 引导脚本渲染线程限制：render / exec 前把 ``scene.render`` 限制为
  ``CPU 核心数 - 2``（下限 1、原有更小 FIXED 保持）；exec 结束恢复原值、
  用户脚本显式改过线程设置则保留；info 不触碰线程设置；
- 引导脚本 GPU 加速：Cycles render 按 OPTIX > CUDA > HIP > ONEAPI > METAL 探测
  并启用可用 GPU（只启用所选后端设备）、``scene.cycles.device="GPU"``；无 GPU
  回退 CPU；EEVEE 不探测；exec 启用 GPU 并在结束后恢复 device（用户改过则保留）；
  render 结果带 ``device`` 字段并进入工具结果 JSON；
- 参数校验错误分支（未知 op、缺 code_file、缺 output、非法 engine / resolution / frame）。
"""

from __future__ import annotations

import json
import os
import stat
import sys

import pytest

from src.tools._blender_runner import BLENDER_RESULT_MARKER, RUNNER_SOURCE
from src.tools._blender_schema import (
    BLENDER_ENGINES,
    BLENDER_OPS,
    OP_GUIDE,
    build_blender_schema,
)
from src.tools import blender as blender_mod
from src.tools.blender import (
    BlenderFunc,
    _build_command,
    _extract_runner_result,
    _normalize_resolution,
    _normalize_timeout,
    _strip_runner_lines,
    _to_native_path,
)

#: 最小合法 PNG 头（8 字节签名 + IHDR，宽 16 高 12），用于 render 图片块回传
_FAKE_PNG = (
    b"\x89PNG\r\n\x1a\n"
    + (13).to_bytes(4, "big")
    + b"IHDR"
    + (16).to_bytes(4, "big")
    + (12).to_bytes(4, "big")
    + b"\x08\x06\x00\x00\x00"
)


def _props() -> dict:
    return build_blender_schema()["function"]["parameters"]["properties"]


# ═══════════════════════════════════════════════════════════════
# schema / 提词
# ═══════════════════════════════════════════════════════════════


def test_schema_shape() -> None:
    schema = build_blender_schema()
    function = schema["function"]
    assert function["name"] == "blender"
    params = function["parameters"]
    assert params["required"] == ["op"]
    assert params["properties"]["op"]["enum"] == list(BLENDER_OPS)
    assert params["properties"]["engine"]["enum"] == list(BLENDER_ENGINES)
    assert set(params["properties"]) == {
        "op", "code_file", "blend", "output", "engine",
        "resolution", "frame", "camera", "timeout",
    }
    # exec 的代码输入只接受文件路径：内联 code 参数不得再暴露
    assert "code" not in params["properties"]
    json.dumps(schema, ensure_ascii=False)


def test_op_guide_rendered_in_description() -> None:
    description = build_blender_schema()["function"]["description"]
    assert list(OP_GUIDE) == list(BLENDER_OPS)
    for op, guide in OP_GUIDE.items():
        assert guide["usage"].lstrip().startswith("{"), op
        assert f'"op":"{op}"' in guide["usage"], op
        assert guide["counter"].strip(), op
        assert f"{op}：✓ {guide['usage']}；✗ {guide['counter']}" in description, op
    # 渲染直接回传图片块的契约必须对模型可见
    assert "回传图片" in description
    # 渲染线程限制（CPU 核心数-2）对模型可见
    assert "渲染线程限制为 CPU 核心数-2" in description
    # GPU 自动启用对模型可见
    assert "Cycles 自动启用可用 GPU" in description
    assert description.count("；✗ ") == len(OP_GUIDE)


# ═══════════════════════════════════════════════════════════════
# 纯函数：命令 / 解析 / 规范化
# ═══════════════════════════════════════════════════════════════


def test_build_command_order() -> None:
    cmd = _build_command("blender", "", "/tmp/runner.py", "/tmp/payload.json")
    assert cmd[:3] == ["blender", "--background", "--factory-startup"]
    assert "--python-exit-code" in cmd and "1" in cmd
    assert cmd[-4:] == ["--python", "/tmp/runner.py", "--", "/tmp/payload.json"]

    with_blend = _build_command(
        "blender", r"C:\scene.blend", r"C:\runner.py", r"C:\payload.json",
    )
    assert with_blend[3] == r"C:\scene.blend"
    assert with_blend[-4:] == ["--python", r"C:\runner.py", "--", r"C:\payload.json"]


def test_extract_runner_result_and_strip() -> None:
    stdout = (
        "Blender 5.3.1\n"
        "hello from bpy\n"
        f'{BLENDER_RESULT_MARKER}{{"ok": true, "result": {{"info": {{"scene": "Scene"}}}}}}\n'
        "Blender quit\n"
    )
    parsed = _extract_runner_result(stdout)
    assert parsed == {"ok": True, "result": {"info": {"scene": "Scene"}}}
    stripped = _strip_runner_lines(stdout)
    assert "hello from bpy" in stripped
    assert BLENDER_RESULT_MARKER not in stripped
    assert _extract_runner_result("no marker here") is None
    assert _extract_runner_result(f"{BLENDER_RESULT_MARKER}not-json") is None


def test_normalize_timeout() -> None:
    assert _normalize_timeout(None) == 120.0
    assert _normalize_timeout(30) == 30.0
    assert _normalize_timeout(0) == 120.0
    assert _normalize_timeout(-5) == 120.0
    assert _normalize_timeout("abc") == 120.0
    assert _normalize_timeout(True) == 120.0
    assert _normalize_timeout(99999) == 600.0


def test_normalize_resolution() -> None:
    assert _normalize_resolution("640x480") == "640x480"
    assert _normalize_resolution("640X480") == "640x480"
    assert _normalize_resolution("640 x 480") == "640x480"
    for bad in ("640", "0x100", "abc", "640x", ""):
        with pytest.raises(ValueError):
            _normalize_resolution(bad)


def test_runner_source_is_self_contained() -> None:
    """引导脚本不 import 项目模块（只在 Blender 自带 Python 中运行）。"""
    assert "import bpy" in RUNNER_SOURCE
    assert "from src" not in RUNNER_SOURCE
    assert "import src" not in RUNNER_SOURCE
    assert BLENDER_RESULT_MARKER == "<<<BLENDER_TOOL_RESULT>>>"


# ═══════════════════════════════════════════════════════════════
# 引导脚本：渲染线程限制（直接 exec RUNNER_SOURCE，用假 bpy 模块）
# ═══════════════════════════════════════════════════════════════


class _FakeObjects(list):
    """假 ``bpy.data.objects``：可迭代（info）且带 get（camera 查找）。"""

    def get(self, name, default=None):
        return default


class _FakeCyclesDevice:
    """假 Cycles 设备（type: OPTIX / CUDA / HIP / ONEAPI / METAL / CPU）。"""

    def __init__(self, name: str, type_: str, use: bool = False):
        self.name = name
        self.type = type_
        self.use = use


class _FakeCyclesPrefs:
    """假 cycles preferences：``refresh_devices`` 后列出所有后端设备 + CPU（同真实 Blender）。"""

    def __init__(self, gpu_backends=()):
        self._gpu_backends = tuple(gpu_backends)
        self.compute_device_type = "NONE"
        self.devices: list = []

    def refresh_devices(self):
        backend = self.compute_device_type
        self.devices = [
            _FakeCyclesDevice(f"GPU ({name})", name, use=(name == backend))
            for name in self._gpu_backends
        ]
        self.devices.append(_FakeCyclesDevice("CPU", "CPU", use=True))
        return self.devices


def _install_fake_bpy(
    monkeypatch, *, threads_mode: str = "AUTO", threads: int = 16,
    engine: str = "BLENDER_EEVEE", gpu_backends=(),
    cycles_device: str = "CPU",
):
    """注入最小假 ``bpy`` 模块（不依赖 Blender）；返回 (scene, render_calls)。"""
    import types as _types

    render_calls: list = []
    render = _types.SimpleNamespace(
        threads_mode=threads_mode,
        threads=threads,
        engine=engine,
        resolution_x=1920,
        resolution_y=1080,
        image_settings=_types.SimpleNamespace(file_format=""),
        filepath="",
    )
    scene = _types.SimpleNamespace(
        render=render,
        camera=None,
        name="Scene",
        frame_current=1,
        frame_start=1,
        frame_end=250,
        frame_set=lambda frame: None,
        cycles=_types.SimpleNamespace(device=cycles_device),
    )

    def _render(write_still=False, **_kwargs):
        render_calls.append(bool(write_still))
        if render.filepath:
            with open(render.filepath, "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\n")
        return {"FINISHED"}

    bpy = _types.ModuleType("bpy")
    bpy.context = _types.SimpleNamespace(
        scene=scene,
        preferences=_types.SimpleNamespace(
            addons={"cycles": _types.SimpleNamespace(
                preferences=_FakeCyclesPrefs(gpu_backends),
            )},
        ),
    )
    bpy.ops = _types.SimpleNamespace(render=_types.SimpleNamespace(render=_render))
    bpy.data = _types.SimpleNamespace(
        objects=_FakeObjects(),
        collections=[],
        materials=[],
        filepath="",
    )
    bpy.app = _types.SimpleNamespace(version_string="5.3.0")
    monkeypatch.setitem(sys.modules, "bpy", bpy)
    return scene, render_calls


def _run_runner(
    monkeypatch, tmp_path, payload: dict, *,
    cpu_count: int = 8, threads_mode: str = "AUTO", threads: int = 16,
    engine: str = "BLENDER_EEVEE", gpu_backends=(), cycles_device: str = "CPU",
):
    """在测试进程内直接 exec ``RUNNER_SOURCE``（假 bpy）；返回 (scene, calls)。"""
    payload_path = tmp_path / "payload.json"
    payload_path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["blender", "--", str(payload_path)])
    monkeypatch.setattr(os, "cpu_count", lambda: cpu_count)
    scene, render_calls = _install_fake_bpy(
        monkeypatch, threads_mode=threads_mode, threads=threads,
        engine=engine, gpu_backends=gpu_backends, cycles_device=cycles_device,
    )
    exec(compile(RUNNER_SOURCE, "<blender-runner>", "exec"), {"__name__": "__main__"})
    return scene, render_calls


def test_runner_render_limits_threads_to_cpu_minus_two(
    monkeypatch, tmp_path, capsys,
) -> None:
    out = tmp_path / "out.png"
    scene, render_calls = _run_runner(
        monkeypatch, tmp_path, {"op": "render", "output": str(out)}, cpu_count=8,
    )
    assert scene.render.threads_mode == "FIXED"
    assert scene.render.threads == 6
    assert render_calls == [True]
    parsed = _extract_runner_result(capsys.readouterr().out)
    assert parsed is not None and parsed["ok"] is True


def test_runner_render_threads_floor_at_one(
    monkeypatch, tmp_path, capsys,
) -> None:
    for cpus in (1, 2, 3):
        scene, _ = _run_runner(
            monkeypatch, tmp_path,
            {"op": "render", "output": str(tmp_path / "o.png")},
            cpu_count=cpus,
        )
        assert scene.render.threads == max(1, cpus - 2), cpus


def test_runner_render_keeps_smaller_fixed_threads(
    monkeypatch, tmp_path, capsys,
) -> None:
    scene, _ = _run_runner(
        monkeypatch, tmp_path,
        {"op": "render", "output": str(tmp_path / "o.png")},
        cpu_count=8, threads_mode="FIXED", threads=2,
    )
    assert scene.render.threads_mode == "FIXED"
    assert scene.render.threads == 2


def test_runner_exec_limits_threads_and_restores_after(
    monkeypatch, tmp_path, capsys,
) -> None:
    script = (
        "import bpy\n"
        "r = bpy.context.scene.render\n"
        "bpy.context.scene.seen = (r.threads_mode, r.threads)\n"
    )
    scene, _ = _run_runner(
        monkeypatch, tmp_path, {"op": "exec", "code": script}, cpu_count=8,
    )
    assert scene.seen == ("FIXED", 6)
    # 脚本未改线程设置 → 恢复原值（AUTO / 16），不把限制写进保存的 .blend
    assert scene.render.threads_mode == "AUTO"
    assert scene.render.threads == 16
    parsed = _extract_runner_result(capsys.readouterr().out)
    assert parsed is not None and parsed["ok"] is True


def test_runner_exec_keeps_user_changed_threads(
    monkeypatch, tmp_path, capsys,
) -> None:
    script = (
        "import bpy\n"
        "r = bpy.context.scene.render\n"
        "r.threads_mode = 'FIXED'\n"
        "r.threads = 3\n"
    )
    scene, _ = _run_runner(
        monkeypatch, tmp_path, {"op": "exec", "code": script}, cpu_count=8,
    )
    assert scene.render.threads_mode == "FIXED"
    assert scene.render.threads == 3


def test_runner_info_does_not_touch_threads(
    monkeypatch, tmp_path, capsys,
) -> None:
    scene, _ = _run_runner(
        monkeypatch, tmp_path, {"op": "info"}, cpu_count=8,
    )
    assert scene.render.threads_mode == "AUTO"
    assert scene.render.threads == 16
    parsed = _extract_runner_result(capsys.readouterr().out)
    assert parsed is not None and parsed["ok"] is True


# ═══════════════════════════════════════════════════════════════
# 引导脚本：GPU 加速（假 bpy 的 cycles preferences / scene.cycles）
# ═══════════════════════════════════════════════════════════════


def _cycles_prefs(monkeypatch):
    """取假 bpy 的 cycles preferences（``_run_runner`` 执行后断言用）。"""
    return sys.modules["bpy"].context.preferences.addons["cycles"].preferences


def test_runner_render_cycles_prefers_optix_gpu(
    monkeypatch, tmp_path, capsys,
) -> None:
    scene, _ = _run_runner(
        monkeypatch, tmp_path,
        {"op": "render", "output": str(tmp_path / "o.png"), "engine": "CYCLES"},
        gpu_backends=("CUDA", "OPTIX"),
    )
    prefs = _cycles_prefs(monkeypatch)
    assert prefs.compute_device_type == "OPTIX"
    assert scene.cycles.device == "GPU"
    # 只启用所选后端的设备（其它后端与 CPU 设备都不启用）
    by_type = {d.type: d for d in prefs.devices}
    assert by_type["OPTIX"].use is True
    assert by_type["CUDA"].use is False
    assert by_type["CPU"].use is False
    parsed = _extract_runner_result(capsys.readouterr().out)
    assert parsed is not None and parsed["ok"] is True
    assert parsed["result"]["device"] == "GPU:OPTIX"


def test_runner_render_cycles_uses_cuda_when_no_optix(
    monkeypatch, tmp_path, capsys,
) -> None:
    scene, _ = _run_runner(
        monkeypatch, tmp_path,
        {"op": "render", "output": str(tmp_path / "o.png"), "engine": "CYCLES"},
        gpu_backends=("HIP", "CUDA"),
    )
    assert _cycles_prefs(monkeypatch).compute_device_type == "CUDA"
    assert scene.cycles.device == "GPU"
    parsed = _extract_runner_result(capsys.readouterr().out)
    assert parsed["result"]["device"] == "GPU:CUDA"


def test_runner_render_cycles_falls_back_to_cpu_without_gpu(
    monkeypatch, tmp_path, capsys,
) -> None:
    scene, _ = _run_runner(
        monkeypatch, tmp_path,
        {"op": "render", "output": str(tmp_path / "o.png"), "engine": "CYCLES"},
        gpu_backends=(),
        cycles_device="GPU",  # 场景原为 GPU 但本机无 GPU → 必须回退 CPU
    )
    assert scene.cycles.device == "CPU"
    parsed = _extract_runner_result(capsys.readouterr().out)
    assert parsed["result"]["device"] == "CPU"


def test_runner_render_eevee_skips_gpu_probe(
    monkeypatch, tmp_path, capsys,
) -> None:
    """EEVEE 本身即 GPU 渲染：不探测 cycles 设备、不改 scene.cycles.device。"""
    scene, _ = _run_runner(
        monkeypatch, tmp_path,
        {"op": "render", "output": str(tmp_path / "o.png")},
        gpu_backends=("OPTIX",), cycles_device="CPU",
    )
    assert _cycles_prefs(monkeypatch).compute_device_type == "NONE"
    assert scene.cycles.device == "CPU"
    parsed = _extract_runner_result(capsys.readouterr().out)
    assert parsed is not None and parsed["ok"] is True
    assert "device" not in parsed["result"]


def test_runner_exec_enables_gpu_and_restores_device(
    monkeypatch, tmp_path, capsys,
) -> None:
    script = (
        "import bpy\n"
        "bpy.context.scene.seen = bpy.context.scene.cycles.device\n"
    )
    scene, _ = _run_runner(
        monkeypatch, tmp_path, {"op": "exec", "code": script},
        engine="CYCLES", gpu_backends=("OPTIX",), cycles_device="CPU",
    )
    assert scene.seen == "GPU"
    # 脚本未改 device → exec 结束恢复原值（不把 GPU 写进保存的 .blend）
    assert scene.cycles.device == "CPU"
    parsed = _extract_runner_result(capsys.readouterr().out)
    assert parsed is not None and parsed["ok"] is True


def test_runner_exec_keeps_user_changed_cycles_device(
    monkeypatch, tmp_path, capsys,
) -> None:
    script = (
        "import bpy\n"
        "bpy.context.scene.cycles.device = 'CPU'\n"
    )
    scene, _ = _run_runner(
        monkeypatch, tmp_path, {"op": "exec", "code": script},
        engine="CYCLES", gpu_backends=("OPTIX",), cycles_device="CPU",
    )
    assert scene.cycles.device == "CPU"


# ═══════════════════════════════════════════════════════════════
# 路径转换 / 可执行文件定位
# ═══════════════════════════════════════════════════════════════


def test_to_native_path_non_cygwin(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    result = _to_native_path(str(tmp_path / "a.blend"))
    assert result == os.path.abspath(str(tmp_path / "a.blend"))


def test_to_native_path_cygwin_prefers_cygpath(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "cygwin")
    calls = []

    class _Completed:
        returncode = 0
        stdout = "C:\\work\\out.png\n"

    def _fake_run(args, **kwargs):
        calls.append(args)
        return _Completed()

    monkeypatch.setattr(blender_mod.subprocess, "run", _fake_run)
    result = _to_native_path("/tmp/out.png")
    assert result == "C:\\work\\out.png"
    assert calls and calls[0][0] == "cygpath" and calls[0][1] == "-w"


def test_to_native_path_cygwin_fallback_mapping(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(sys, "platform", "cygwin")

    def _boom(args, **kwargs):
        raise OSError("cygpath not found")

    monkeypatch.setattr(blender_mod.subprocess, "run", _boom)
    # 非 /cygdrive 前缀且 cygpath 不可用时原样返回绝对路径
    result = _to_native_path("/tmp/out.png")
    assert isinstance(result, str) and result.startswith("/")
    # /cygdrive/<盘>/<路径> → <盘>:\<路径>
    mapped = _to_native_path("/cygdrive/c/work/out.png")
    assert mapped == "C:\\work\\out.png"


def test_discover_blender_bin_priority(monkeypatch) -> None:
    monkeypatch.setattr(blender_mod, "_config_blender_bin", lambda: "/cfg/blender")
    assert blender_mod._discover_blender_bin() == "/cfg/blender"

    monkeypatch.setattr(blender_mod, "_config_blender_bin", lambda: "")
    monkeypatch.setenv("BLENDER_BIN", "/env/blender")
    assert blender_mod._discover_blender_bin() == "/env/blender"

    monkeypatch.delenv("BLENDER_BIN", raising=False)
    monkeypatch.setattr(blender_mod.shutil, "which", lambda name: "/path/blender")
    assert blender_mod._discover_blender_bin() == "/path/blender"

    monkeypatch.setattr(blender_mod.shutil, "which", lambda name: None)
    monkeypatch.setattr(blender_mod, "_scan_common_install_dirs", lambda: "/scan/blender")
    assert blender_mod._discover_blender_bin() == "/scan/blender"


# ═══════════════════════════════════════════════════════════════
# 参数校验
# ═══════════════════════════════════════════════════════════════


def test_validate_args_errors() -> None:
    assert "未知 op" in BlenderFunc(op="nope")._validate_args()
    assert "需要 code_file" in BlenderFunc(op="exec")._validate_args()
    assert "只接受文件路径" in BlenderFunc(op="exec")._validate_args()
    assert BlenderFunc(op="exec", code_file="scripts/a.py")._validate_args() == ""
    assert "需要 output" in BlenderFunc(op="render")._validate_args()
    assert "需要 output" in BlenderFunc(op="save")._validate_args()
    assert "未知 engine" in BlenderFunc(
        op="render", output="a.png", engine="NOPE",
    )._validate_args()
    assert "resolution" in BlenderFunc(
        op="render", output="a.png", resolution="640",
    )._validate_args()
    assert "frame" in BlenderFunc(
        op="render", output="a.png", frame="abc",
    )._validate_args()
    assert BlenderFunc(op="info")._validate_args() == ""
    ok = BlenderFunc(op="render", output="a.png", resolution="320x240", frame="3")
    assert ok._validate_args() == ""
    assert ok.resolution == "320x240" and ok.frame == 3


# ═══════════════════════════════════════════════════════════════
# 端到端（假 blender 可执行脚本）
# ═══════════════════════════════════════════════════════════════

_FAKE_BLENDER = r'''#!{python}
import json
import os
import sys
import time

argv = sys.argv[1:]
payload_path = argv[argv.index("--") + 1]
with open(payload_path, "r", encoding="utf-8") as fh:
    payload = json.load(fh)
op = payload.get("op")
code = payload.get("code") or ""
MARKER = "<<<BLENDER_TOOL_RESULT>>>"

if "SLEEP" in code:
    time.sleep(30)
    sys.exit(0)
if "FAIL" in code:
    sys.stderr.write("boom\n")
    print(MARKER + json.dumps({{"ok": False, "error": "RuntimeError: boom"}}))
    sys.exit(1)
if op == "exec":
    print("printed-by-fake")
    print("CODE=" + code.replace("\n", "|"))
    result = {{}}
    if payload.get("output"):
        with open(payload["output"], "wb") as fh:
            fh.write(b"SAVED")
        result["saved"] = payload["output"]
    print(MARKER + json.dumps({{"ok": True, "result": result}}))
    sys.exit(0)
if op == "info":
    print(MARKER + json.dumps({{"ok": True, "result": {{"info": {{"scene": "Scene", "objects": []}}}}}}))
    sys.exit(0)
if op == "render":
    with open(payload["output"], "wb") as fh:
        fh.write(bytes.fromhex("{png_hex}"))
    print(MARKER + json.dumps({{"ok": True, "result": {{"output": payload["output"], "device": "GPU:OPTIX"}}}}))
    sys.exit(0)
if op == "save":
    with open(payload["output"], "wb") as fh:
        fh.write(b"BLENDER")
    print(MARKER + json.dumps({{"ok": True, "result": {{"output": payload["output"]}}}}))
    sys.exit(0)
print(MARKER + json.dumps({{"ok": False, "error": "unknown op"}}))
sys.exit(1)
'''


@pytest.fixture()
def fake_blender(tmp_path, monkeypatch):
    script = tmp_path / "fake_blender.py"
    script.write_text(
        _FAKE_BLENDER.format(python=sys.executable, png_hex=_FAKE_PNG.hex()),
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setattr(
        BlenderFunc, "_resolve_binary", staticmethod(lambda: str(script)),
    )
    # 假 blender 运行在当前的 POSIX Python 下：绕过 Cygwin → Windows 路径转换，
    # 直接把 POSIX 绝对路径传给假脚本（真实 Blender 的路径转换由上面的
    # _to_native_path 单测覆盖）。
    monkeypatch.setattr(
        blender_mod,
        "_to_native_path",
        lambda p: os.path.abspath(os.path.expanduser(p)) if p else p,
    )
    return script


def _parse_result(text: str) -> dict:
    return json.loads(text)


def _write_script(tmp_path, content: str, name: str = "script.py") -> str:
    """写一个 bpy 脚本文件并返回其路径（exec 只接受文件路径）。"""
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return str(path)


async def test_execute_exec_success(fake_blender, tmp_path) -> None:
    script = _write_script(tmp_path, "print('from-file')\nprint(1)\n")
    text = await BlenderFunc(op="exec", code_file=script).execute()
    data = _parse_result(text)
    assert data["op"] == "exec"
    assert data["code_file"] == script
    assert data["returncode"] == 0
    assert "printed-by-fake" in data["stdout"]
    # 脚本文件内容被读入并交给 Blender（含换行）
    assert "CODE=print('from-file')|print(1)" in data["stdout"]
    assert BLENDER_RESULT_MARKER not in data["stdout"]


async def test_execute_exec_with_output_saves_blend(fake_blender, tmp_path) -> None:
    """exec 带 output：一次调用完成「执行 + 保存」。"""
    out = tmp_path / "saved.blend"
    script = _write_script(tmp_path, "print(1)\n")
    data = _parse_result(
        await BlenderFunc(
            op="exec", code_file=script, output=str(out),
        ).execute(),
    )
    assert data["returncode"] == 0
    assert data["output"] == str(out)
    assert out.read_bytes() == b"SAVED"


async def test_execute_info_success(fake_blender) -> None:
    data = _parse_result(await BlenderFunc(op="info").execute())
    assert data["op"] == "info"
    assert data["info"]["scene"] == "Scene"


async def test_execute_save_success(fake_blender, tmp_path) -> None:
    out = tmp_path / "scene.blend"
    data = _parse_result(
        await BlenderFunc(op="save", output=str(out)).execute(),
    )
    assert data["op"] == "save"
    assert data["returncode"] == 0
    assert out.read_bytes() == b"BLENDER"


async def test_execute_render_returns_image_block(
    fake_blender, tmp_path, monkeypatch,
) -> None:
    from src import paths

    monkeypatch.setattr(paths, "CHAT_ATTACHMENTS_DIR", tmp_path / "attachments")
    monkeypatch.setattr(
        BlenderFunc, "_model_supports_images", lambda self: True,
    )
    out = tmp_path / "render.png"
    func = BlenderFunc(op="render", output=str(out))
    text = await func.execute()
    data = _parse_result(text)
    assert data["op"] == "render"
    assert data["returncode"] == 0
    # 引导脚本回传的渲染设备标签进入工具结果
    assert data["device"] == "GPU:OPTIX"
    assert out.is_file()
    assert func.result_blocks is not None
    assert func.result_blocks[0] == {"type": "text", "text": text}
    image_block = func.result_blocks[1]
    assert image_block["type"] == "image"
    ref = image_block["attachment"]
    assert ref["mediaType"] == "image/png"
    assert (ref["width"], ref["height"]) == (16, 12)


async def test_execute_render_without_multimodal_omits_blocks(
    fake_blender, tmp_path, monkeypatch,
) -> None:
    from src import paths

    monkeypatch.setattr(paths, "CHAT_ATTACHMENTS_DIR", tmp_path / "attachments")
    monkeypatch.setattr(
        BlenderFunc, "_model_supports_images", lambda self: False,
    )
    out = tmp_path / "render.png"
    func = BlenderFunc(op="render", output=str(out))
    text = await func.execute()
    assert _parse_result(text)["returncode"] == 0
    assert func.result_blocks is None


async def test_execute_failure_reports_error(fake_blender, tmp_path) -> None:
    script = _write_script(tmp_path, "FAIL here\n")
    data = _parse_result(
        await BlenderFunc(op="exec", code_file=script).execute(),
    )
    assert data["returncode"] == 1
    assert "boom" in data["error"] or "RuntimeError" in data["error"]
    assert "boom" in data["stderr"]


async def test_execute_timeout_kills_process(fake_blender, tmp_path) -> None:
    script = _write_script(tmp_path, "SLEEP\n")
    data = _parse_result(
        await BlenderFunc(op="exec", code_file=script, timeout=0.5).execute(),
    )
    assert "超时" in data["error"]


async def test_execute_missing_code_file(fake_blender, tmp_path) -> None:
    missing = tmp_path / "nope.py"
    data = _parse_result(
        await BlenderFunc(op="exec", code_file=str(missing)).execute(),
    )
    assert "code_file 文件不存在" in data["error"]


async def test_execute_code_file_is_directory(fake_blender, tmp_path) -> None:
    folder = tmp_path / "scripts"
    folder.mkdir()
    data = _parse_result(
        await BlenderFunc(op="exec", code_file=str(folder)).execute(),
    )
    assert "code_file 不是普通文件" in data["error"]


async def test_execute_code_file_not_utf8(fake_blender, tmp_path) -> None:
    path = tmp_path / "bad.py"
    path.write_bytes(b"\xff\xfe\x00bad")
    data = _parse_result(
        await BlenderFunc(op="exec", code_file=str(path)).execute(),
    )
    assert "UTF-8" in data["error"]


async def test_execute_legacy_inline_code_rejected(fake_blender) -> None:
    """旧的内联 code 参数不再被接受（缺 code_file → 可读错误，不执行）。

    真实调度走 ``ToolRegistry.dispatch → from_args``：多余参数被忽略，
    这里用 ``from_args`` 复现同一路径。
    """
    func = BlenderFunc.from_args({"op": "exec", "code": "print(1)"})
    data = _parse_result(await func.execute())
    assert "需要 code_file" in data["error"]


async def test_execute_missing_blender(monkeypatch) -> None:
    monkeypatch.setattr(BlenderFunc, "_resolve_binary", staticmethod(lambda: ""))
    data = _parse_result(await BlenderFunc(op="info").execute())
    assert "未找到 Blender" in data["error"]


async def test_execute_missing_blend_file(fake_blender, tmp_path) -> None:
    missing = tmp_path / "nope.blend"
    data = _parse_result(
        await BlenderFunc(op="info", blend=str(missing)).execute(),
    )
    assert "blend 文件不存在" in data["error"]


async def test_execute_unknown_op(fake_blender) -> None:
    data = _parse_result(await BlenderFunc(op="bogus").execute())
    assert "未知 op" in data["error"]
