"""bash_opt 的 GUI 能力边界（只保留光标操作、截图、键盘输入）。

覆盖：
- schema 的 op 枚举只含保留项，已清理的 GUI op 不得出现；
- 运行时对已清理 op 返回可读的「未知操作」而不是静默执行；
- 缺少任务时 read 给出明确提示（不触碰任务表之外的行为）；
- 截图（op=screenshot 与 GUI 输入后的自动截图）直接返回图片块、不保存
  截图文件（附件库为内容寻址存储，与 read_image 一致）。
"""

from __future__ import annotations

import json
import os

import pytest

from src.tools._bash_opt_schema import build_bash_opt_schema
from src.tools._screenshot import CaptureResult, ScreenshotError
from src.tools._window_input.result import InputResult
from src.tools.bash_opt import BashOptFunc


class _FakeAgent:
    """最小 Agent 替身：仅提供 bash_opt 依赖的后台任务表。"""

    def __init__(self) -> None:
        self._background_tasks: dict = {}


def _schema_props() -> dict:
    return build_bash_opt_schema()["function"]["parameters"]["properties"]


def _schema_item_props() -> dict:
    return _schema_props()["ops"]["items"]["properties"]


def test_schema_only_exposes_retained_ops() -> None:
    enum = set(_schema_item_props()["op"]["enum"])
    assert enum == {
        "read", "wait_all", "kill", "stdin", "close_stdin", "keys", "screenshot",
        "click", "move", "hover", "drag", "scroll", "key", "type", "release",
        "list_app",
    }


def test_schema_parameter_surface_is_trimmed() -> None:
    """顶层只留任务级参数；op 及 op 参数全部在 ops 数组元素内。"""
    params = build_bash_opt_schema()["function"]["parameters"]
    assert params["required"] == ["ops"]
    assert set(_schema_props()) == {"task_id", "ops", "timeout", "max_lines"}
    assert params["properties"]["ops"]["type"] == "array"
    assert params["properties"]["ops"]["items"]["required"] == ["op"]
    assert set(_schema_item_props()) == {
        # 操作与任务级可覆盖项
        "op", "task_id", "timeout", "max_lines",
        # 终端操作参数
        "text", "newline", "encoding", "key",
        # 截图与目标窗口（截图不保存文件，不再有 path 参数）
        "crop", "screen", "window",
        # 光标操作
        "x", "y", "button", "count", "direction", "amount",
        "from_x", "from_y", "to_x", "to_y",
        # 已安装应用枚举过滤（list_app）
        "filter", "app_type",
    }


def test_removed_gui_params_not_exposed() -> None:
    props = _schema_item_props()
    for name in (
        "element", "window_action", "clipboard_action", "template", "query",
        "ocr_lang", "macro", "actions", "wait_for", "diff", "color", "boxes",
        # 调参项（长按 / 连按 / 平滑 / 相对位移 / 投递方式 / 按键阶段等）
        "hold", "interval", "dwell", "duration", "steps", "method",
        "phase", "repeat", "relative_event", "hold_keys", "modifiers",
        "grid", "shot", "settle", "dx", "dy", "keys", "buttons",
        # 截图不再落盘文件（结果直接作为图片返回）
        "path",
    ):
        assert name not in props


def test_removed_params_are_ignored_by_from_args() -> None:
    """模型误传已删除的参数时只记录日志，不阻断执行（参数面已收敛）。"""
    func = BashOptFunc.from_args({
        "task_id": "bg-1",
        "ops": [{"op": "click", "x": 1, "y": 2}],
        "op": "click", "text": "old", "hold": 3, "method": "message",
        "shot": True, "settle": 1,
    })
    assert isinstance(func, BashOptFunc)
    for name in ("hold", "method", "shot", "settle"):
        assert not hasattr(func, name)
    func._apply_step({"op": "click", "x": 1, "y": 2})
    action = func._build_input_action()
    assert action.name == "click"
    assert action.x == 1 and action.y == 2


@pytest.mark.asyncio
async def test_removed_op_returns_unknown_with_supported_list() -> None:
    func = BashOptFunc(ops=[{"op": "windows"}])
    func.set_agent(_FakeAgent())
    payload = json.loads(await func.execute())
    item = payload["results"][0]
    assert item["op"] == "windows" and item["ok"] is False
    assert "未知操作: windows" in item["error"]
    assert "screenshot" in item["error"]
    assert "click" in item["error"]


@pytest.mark.asyncio
async def test_read_without_task_explains_requirement() -> None:
    func = BashOptFunc(ops=[{"op": "read"}], task_id="bg-missing")
    func.set_agent(_FakeAgent())
    payload = json.loads(await func.execute())
    item = payload["results"][0]
    assert item["op"] == "read" and item["ok"] is False
    assert "后台任务不存在" in item["error"]
    assert "timeout=-1" in item["error"]


# ── 截图：直接返回图片（不保存文件） ───────────────────────


class _RunningTaskAgent:
    """带一个运行中任务的 Agent 替身（记录里有可截图 / 注入的 pid）。"""

    def __init__(self, pid: int = 4242) -> None:
        self._background_tasks = {"bg-1": {"pid": pid}}


def _input_result(action: str = "click") -> InputResult:
    return InputResult(action=action, backend="fake", window_pid=4242,
                       window_title="demo", detail={"x": 1, "y": 2})


def _capture_result(path: str = "") -> CaptureResult:
    return CaptureResult(path=path, width=800, height=600,
                         window_pid=4242, window_title="demo",
                         backend="fake", window_x=10, window_y=20)


def _png_bytes(width: int = 4, height: int = 3) -> bytes:
    from src.tools._screenshot import png

    rgb = bytes((index * 37) & 0xFF for index in range(width * height * 3))
    return png.encode_png_rgb(width, height, rgb)


def _patch_capable(monkeypatch, capable: bool = True) -> None:
    """替模型图像能力门禁（测试 Agent 没有模型档案配置：直接注入判定结果）。"""
    message = None if capable else "(当前模型未声明图像输入（测试禁用）)"
    monkeypatch.setattr(
        BashOptFunc, "_image_capability_error", staticmethod(lambda agent: message),
    )


def _patch_attachments_dir(monkeypatch, tmp_path) -> None:
    import src.paths as paths

    monkeypatch.setattr(paths, "CHAT_ATTACHMENTS_DIR", tmp_path / "attachments")


def _patch_input(monkeypatch, action: str = "click") -> None:
    async def fake_send(self, pid, act):
        return _input_result(action)

    monkeypatch.setattr(BashOptFunc, "_send_input_with_retry", fake_send)


def _patch_capture(monkeypatch, data: bytes | None = None, *, seen=None) -> None:
    png_bytes = _png_bytes() if data is None else data

    async def fake_capture(self, rec, *, crop, window, screen):
        if seen is not None:
            seen.update(crop=crop, window=window, screen=screen)
        return {"result": _capture_result(), "data": png_bytes, "region": None}

    monkeypatch.setattr(BashOptFunc, "_screenshot_target", fake_capture)


def test_capture_result_to_dict_omits_empty_path() -> None:
    """内存返回形态 path 为空串：to_dict 不输出误导性的空 path 字段。"""
    assert "path" not in _capture_result("").to_dict()
    assert _capture_result("/tmp/a.png").to_dict()["path"] == "/tmp/a.png"


def test_capture_process_window_bytes_cleans_temp_file() -> None:
    """字节形态截图不保留文件：返回 PNG 字节、path 为空、临时文件已删除。"""
    from src.tools import _screenshot

    png_bytes = _png_bytes()

    class _FakeBackend:
        name = "fake-bytes"

        def __init__(self) -> None:
            self.written_path = None

        def supports(self) -> bool:
            return True

        def capture(self, pid, path, crop=None, window=None, grid=None):
            self.written_path = path
            with open(path, "wb") as handle:
                handle.write(png_bytes)
            return CaptureResult(
                path=path, width=4, height=3, window_pid=pid,
                window_title="demo", backend=self.name,
            )

    backend = _FakeBackend()
    undo = _screenshot.register_backend(backend, prepend=True)
    try:
        result, data = _screenshot.capture_process_window_bytes(4242)
    finally:
        undo()
    assert data == png_bytes
    assert result.path == ""
    assert backend.written_path is not None
    assert not os.path.exists(backend.written_path)
    assert not os.path.exists(os.path.dirname(backend.written_path))


def test_store_png_image_passthrough_and_downscale(monkeypatch, tmp_path) -> None:
    """预算内 PNG 字节直通存附件；超预算时降采样并返回原始尺寸。"""
    from src.core.attachments import load_image
    from src.tools import read_image as read_image_mod

    _patch_attachments_dir(monkeypatch, tmp_path)
    png_bytes = _png_bytes(16, 12)

    stored = read_image_mod.store_png_image(png_bytes)
    assert stored["media_type"] == "image/png"
    assert (stored["width"], stored["height"]) == (16, 12)
    assert stored["original_dimensions"] is None
    data, _meta = load_image(
        stored["ref"]["attachmentId"], expected_bytes=stored["ref"]["bytes"])
    assert data == png_bytes

    pytest.importorskip("PIL.Image")
    monkeypatch.setattr(read_image_mod, "_NORMALIZED_MAX_PIXELS", 16)
    resized = read_image_mod.store_png_image(png_bytes)
    assert resized["original_dimensions"] == (16, 12)
    assert resized["width"] * resized["height"] <= 16
    assert resized["media_type"] == "image/jpeg"


def test_apply_stored_size_reports_downscale_ratio() -> None:
    """降采样后元信息给出展示尺寸、原始尺寸与坐标换算倍数。"""
    shot = {"width": 800, "height": 600}
    stored = {"width": 400, "height": 300,
              "original_dimensions": (800, 600)}
    note = BashOptFunc._apply_stored_size(shot, stored)
    assert shot["width"] == 400 and shot["height"] == 300
    assert shot["original_dimensions"] == {"width": 800, "height": 600}
    assert "2.00" in note


@pytest.mark.asyncio
async def test_screenshot_returns_image_block_without_saving_file(
        monkeypatch, tmp_path) -> None:
    """op=screenshot 直接返回图片块（同 read_image），不保存任何截图文件。"""
    from src.core.attachments import load_image

    _patch_capable(monkeypatch)
    _patch_attachments_dir(monkeypatch, tmp_path)
    png_bytes = _png_bytes()
    _patch_capture(monkeypatch, png_bytes)

    func = BashOptFunc(ops=[{"op": "screenshot"}], task_id="bg-1")
    func.set_agent(_RunningTaskAgent())
    text = await func.execute()

    payload = json.loads(text)
    assert payload["task_id"] == "bg-1"
    item = payload["results"][0]
    assert item["op"] == "screenshot" and item["ok"] is True
    assert "path" not in item
    assert item["width"] == 800 and item["height"] == 600
    assert "图片" in item["hint"]
    assert "read_image" not in item["hint"]

    blocks = func.result_blocks
    assert blocks is not None and len(blocks) == 2
    assert blocks[0] == {"type": "text", "text": text}
    assert blocks[1]["type"] == "image"
    ref = blocks[1]["attachment"]
    data, _meta = load_image(ref["attachmentId"], expected_bytes=ref["bytes"])
    assert data == png_bytes

    # 除内容寻址附件库外，没有落盘任何截图文件
    outside = [
        path for path in tmp_path.rglob("*")
        if path.is_file() and "attachments" not in path.parts
    ]
    assert outside == []


@pytest.mark.asyncio
async def test_screenshot_rejected_when_model_cannot_view_images(monkeypatch) -> None:
    """模型未声明图像输入时：与 read_image 一致返回可读错误且不截图。"""
    _patch_capable(monkeypatch, capable=False)

    async def fail_capture(*args, **kwargs):
        raise AssertionError("模型不支持图像输入时不应截图")

    monkeypatch.setattr(BashOptFunc, "_screenshot_target", fail_capture)
    func = BashOptFunc(ops=[{"op": "screenshot"}], task_id="bg-1")
    func.set_agent(_RunningTaskAgent())
    payload = json.loads(await func.execute())

    item = payload["results"][0]
    assert item["ok"] is False
    assert "图像输入" in item["error"]
    assert func.result_blocks is None


@pytest.mark.asyncio
async def test_input_op_auto_screenshots_after_input(
        monkeypatch, tmp_path) -> None:
    """GUI 输入 op 注入成功后自动截图，图片随结果返回（无需 path）。"""
    _patch_capable(monkeypatch)
    _patch_attachments_dir(monkeypatch, tmp_path)
    _patch_input(monkeypatch)
    seen: dict = {}
    _patch_capture(monkeypatch, seen=seen)

    func = BashOptFunc(ops=[{"op": "click", "x": 120, "y": 80}],
                       task_id="bg-1")
    func.set_agent(_RunningTaskAgent())
    text = await func.execute()
    payload = json.loads(text)
    item = payload["results"][0]

    shot = item["screenshot"]
    assert "path" not in shot
    assert seen == {"crop": None, "window": None, "screen": None}
    # 输入结果本身不受影响
    assert item["op"] == "click" and item["ok"] is True
    assert item["action"] == "click"
    assert item["window_pid"] == 4242
    assert "自动截图" in item["hint"]
    # 图片块随结果返回（与 read_image 同一形态）
    blocks = func.result_blocks
    assert blocks is not None and len(blocks) == 2
    assert blocks[0] == {"type": "text", "text": text}
    assert blocks[1]["type"] == "image"
    assert blocks[1]["attachment"]["attachmentId"].startswith("sha256:")


@pytest.mark.asyncio
async def test_input_op_release_does_not_screenshot(monkeypatch) -> None:
    """release 只释放全局按键 / 鼠标按钮，不触发自动截图。"""
    _patch_capable(monkeypatch)
    _patch_input(monkeypatch, action="release")

    async def fail_capture(*args, **kwargs):
        raise AssertionError("release 不应截图")

    monkeypatch.setattr(BashOptFunc, "_screenshot_target", fail_capture)
    func = BashOptFunc(ops=[{"op": "release"}])
    func.set_agent(_RunningTaskAgent())
    payload = json.loads(await func.execute())
    item = payload["results"][0]

    assert item["op"] == "release" and item["ok"] is True
    assert "screenshot" not in item
    assert "screenshot_error" not in item
    assert func.result_blocks is None


@pytest.mark.asyncio
async def test_input_op_screenshot_failure_keeps_input_result(monkeypatch) -> None:
    """截图失败不回滚已完成的输入：结果保留动作细节并给出 screenshot_error。"""
    _patch_capable(monkeypatch)
    _patch_input(monkeypatch)

    async def fail_capture(*args, **kwargs):
        raise ScreenshotError("窗口当前不可见")

    monkeypatch.setattr(BashOptFunc, "_screenshot_target", fail_capture)
    func = BashOptFunc(ops=[{"op": "key", "key": "ctrl+s"}], task_id="bg-1")
    func.set_agent(_RunningTaskAgent())
    payload = json.loads(await func.execute())
    item = payload["results"][0]

    assert item["ok"] is True
    assert "screenshot" not in item
    assert "窗口当前不可见" in item["screenshot_error"]
    assert item["window_pid"] == 4242
    assert func.result_blocks is None


@pytest.mark.asyncio
async def test_input_op_capability_error_keeps_input_result(monkeypatch) -> None:
    """模型不支持图像输入：输入照常生效，截图错误写入 screenshot_error。"""
    _patch_capable(monkeypatch, capable=False)
    _patch_input(monkeypatch, action="type")

    async def fail_capture(*args, **kwargs):
        raise AssertionError("模型不支持图像输入时不应截图")

    monkeypatch.setattr(BashOptFunc, "_screenshot_target", fail_capture)
    func = BashOptFunc(ops=[{"op": "type", "text": "hello"}], task_id="bg-1")
    func.set_agent(_RunningTaskAgent())
    payload = json.loads(await func.execute())
    item = payload["results"][0]

    assert item["ok"] is True
    assert "screenshot" not in item
    assert "图像输入" in item["screenshot_error"]
    assert item["action"] == "type"
    assert func.result_blocks is None


@pytest.mark.asyncio
async def test_capture_after_input_without_window_reports_error() -> None:
    """没有可截图窗口（rec=None）时返回可读提示而不是异常。"""
    func = BashOptFunc(ops=[{"op": "click"}], task_id="bg-1")
    fields, ref = await func._capture_after_input(None)
    assert ref is None
    assert "没有可截图的窗口" in fields["screenshot_error"]
