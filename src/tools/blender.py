"""blender — 无头 Blender（bpy）场景操作工具。

通过 ``blender --background --python <runner>`` 在 Blender 自带 Python 中执行
bpy 场景操作，op 分派（schema 见 ``_blender_schema.py``）：

- ``exec``：执行 ``code_file`` 指向的 bpy 脚本文件（**只接受文件路径**，读取
  文件内容后交给引导脚本执行），返回 stdout / stderr / returncode；
- ``render``：渲染 PNG 到 ``output`` 并（模型支持多模态时）把图片作为图片块
  回传（走内容寻址附件库，与 ``read_image`` 同一路径）；
- ``info``：返回场景摘要 JSON（对象 / 材质 / 相机 / 帧范围 / 渲染设置）；
- ``save``：保存 ``.blend`` 到 ``output``。

实现要点：

- **可执行文件定位**：chatrc.json 的 ``blender_bin``（``src.config.BLENDER_BIN``）
  > 环境变量 ``BLENDER_BIN`` > ``PATH`` 中的 ``blender`` > 常见安装目录
  （Windows ``Program Files/Blender Foundation/Blender */blender.exe``、
  macOS ``/Applications/Blender.app``）；
- **路径转换**：Blender 是原生程序，Cygwin / MSYS2 下 ``/cygdrive/...`` 路径
  必须转成 Windows 路径（优先 ``cygpath -w``，回退按 ``/cygdrive/<盘>`` 规则
  映射）——否则 Blender 把 ``/tmp/x`` 当成 ``C:\\tmp\\x`` 写偏；
- **引导脚本**：``_blender_runner.py`` 的源码写进临时目录，payload 以 JSON
  文件传入（避免把任意代码拼进命令行 / 引号转义问题）；
- **渲染线程**：``render`` / ``exec`` 执行前把场景渲染线程限制为
  ``CPU 核心数 - 2``（``threads_mode="FIXED"``、至少 1；场景原有更小的 FIXED
  线程数保持）——Blender 默认占满全部核心，渲染期间会把 TUI 渲染线程
  （60Hz 帧 + 帧内输入处理）的 CPU 抢走导致输入卡顿；``exec`` 结束后线程设置
  未被用户脚本改动则恢复原值（不把机器绑定的线程数写进保存的 .blend）；
- **GPU 加速**：``render`` / ``exec`` 前在 Blender 进程内探测并启用可用的
  Cycles GPU 设备（后端优先级 OptiX > CUDA > HIP > OneAPI > Metal），Cycles 设
  ``scene.cycles.device="GPU"``，无 GPU 时回退 CPU；EEVEE / WORKBENCH 本身即
  GPU 渲染（无头模式走 Vulkan / OpenGL），无需设置。偏好改动只在当前进程
  （``--factory-startup`` 不读用户偏好、也不写回）；``render`` 结果带
  ``device`` 字段（``GPU:OPTIX`` / ``CPU``，非 Cycles 时缺省）；
- **超时 / 取消**：``asyncio.wait_for`` 超时后杀子进程；取消向上传播前同样
  先杀子进程；临时目录在 ``finally`` 清理；
- **输出**：结果文本是 JSON 字符串（``returncode`` / ``stdout`` / ``stderr`` /
  ``error``），与 ``bash`` / ``bash_opt`` 的结构化结果一致，历史回放由
  ``tool_output_display`` 转为人读文本。
"""

from __future__ import annotations

import asyncio
import glob
import json
import logging
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from typing import Any, Optional

from .base import Func
from ._blender_runner import BLENDER_RESULT_MARKER, RUNNER_SOURCE
from ._blender_schema import BLENDER_ENGINES, BLENDER_OPS, build_blender_schema

logger = logging.getLogger(__name__)

#: 子进程输出（stdout / stderr）单流返回字符上限（保留尾部最新内容）
_MAX_OUTPUT_CHARS = 20_000

#: 超时默认值与上限（秒）
_DEFAULT_TIMEOUT = 120.0
_MAX_TIMEOUT = 600.0

#: 分辨率参数格式（``WxH``）
_RESOLUTION_RE = re.compile(r"^(\d+)\s*[xX×]\s*(\d+)$")


# ═══════════════════════════════════════════════════════════════
# Blender 可执行文件定位
# ═══════════════════════════════════════════════════════════════


def _config_blender_bin() -> str:
    """chatrc.json 的 ``blender_bin``（缺失 / 读取失败返回空串）。"""
    try:
        from ..config import BLENDER_BIN

        return str(BLENDER_BIN or "").strip()
    except Exception:
        logger.debug("读取 BLENDER_BIN 配置失败（按未配置处理）", exc_info=True)
        return ""


def _version_key(path: str) -> tuple:
    """从安装路径提取版本号（用于 Windows 多版本并存时取最新版）。"""
    numbers = re.findall(r"\d+", os.path.dirname(path))
    return tuple(int(n) for n in numbers) if numbers else (0,)


def _scan_common_install_dirs() -> str:
    """扫描常见 Blender 安装目录，返回最新版本的可执行文件路径。"""
    candidates: list[str] = []
    for env_name in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(env_name)
        if not base:
            continue
        pattern = os.path.join(base, "Blender Foundation", "Blender *", "blender.exe")
        try:
            candidates.extend(glob.glob(pattern))
        except Exception:
            continue
    mac_app = "/Applications/Blender.app/Contents/MacOS/Blender"
    if os.path.isfile(mac_app):
        candidates.append(mac_app)
    existing = [c for c in candidates if os.path.isfile(c)]
    if not existing:
        return ""
    return max(existing, key=_version_key)


def _discover_blender_bin() -> str:
    """定位 Blender 可执行文件（配置 > 环境变量 > PATH > 常见安装目录）。"""
    configured = _config_blender_bin()
    if configured:
        return configured
    env_bin = os.environ.get("BLENDER_BIN", "").strip()
    if env_bin:
        return env_bin
    for name in ("blender", "blender.exe"):
        found = shutil.which(name)
        if found:
            return found
    return _scan_common_install_dirs()


# ═══════════════════════════════════════════════════════════════
# 路径转换（Cygwin / MSYS2 → Windows 路径）
# ═══════════════════════════════════════════════════════════════


def _to_native_path(path: str) -> str:
    """把项目路径转为可传给 Blender 原生进程的绝对路径。

    Cygwin / MSYS2 的 Python 看到的是 POSIX 路径（如 ``/tmp/x``），而
    ``blender.exe`` 是原生 Windows 程序，会把 ``/tmp/x`` 解释成
    ``C:\\tmp\\x``。优先用 ``cygpath -w`` 转换，不可用时按
    ``/cygdrive/<盘>/...``（或 ``/<盘>/...``）规则映射。其他平台原样
    返回绝对路径。
    """
    if not path:
        return path
    expanded = os.path.abspath(os.path.expanduser(str(path)))
    platform = (sys.platform or "").lower()
    if not platform.startswith(("cygwin", "msys")):
        return expanded
    try:
        completed = subprocess.run(
            ["cygpath", "-w", expanded],
            capture_output=True, text=True, timeout=10,
        )
        converted = completed.stdout.strip()
        if completed.returncode == 0 and converted:
            return converted
    except Exception:
        logger.debug("cygpath 转换失败，回退路径映射: %s", expanded, exc_info=True)
    match = re.match(r"^/(?:cygdrive/)?([A-Za-z])(?:/(.*))?$", expanded)
    if match:
        drive = match.group(1).upper()
        rest = (match.group(2) or "").replace("/", "\\")
        return f"{drive}:\\{rest}" if rest else f"{drive}:\\"
    return expanded


# ═══════════════════════════════════════════════════════════════
# 命令构建 / 输出解析（纯函数，便于测试）
# ═══════════════════════════════════════════════════════════════


def _build_command(
    blender_bin: str,
    blend_path: str,
    runner_path: str,
    payload_path: str,
) -> list:
    """构建 Blender 命令行。

    ``--factory-startup`` 屏蔽用户 startup.blend / 启动插件，保证脚本确定性；
    ``--python-exit-code 1`` 让引导脚本异常时 Blender 以非零码退出；payload
    路径放在 ``--`` 之后，供引导脚本从 ``sys.argv`` 读取。
    """
    cmd = [blender_bin, "--background", "--factory-startup"]
    if blend_path:
        cmd.append(blend_path)
    cmd += ["--python-exit-code", "1", "--python", runner_path, "--", payload_path]
    return cmd


def _extract_runner_result(stdout_text: str) -> Optional[dict]:
    """从 stdout 提取引导脚本的哨兵结果行（最后一行有效哨兵）。"""
    for line in reversed((stdout_text or "").splitlines()):
        _head, sep, tail = line.partition(BLENDER_RESULT_MARKER)
        if not sep:
            continue
        try:
            data = json.loads(tail.strip())
        except (ValueError, TypeError):
            return None
        return data if isinstance(data, dict) else None
    return None


def _strip_runner_lines(stdout_text: str) -> str:
    """去掉哨兵结果行，保留 Blender / 用户代码的普通 stdout。"""
    lines = [
        line for line in (stdout_text or "").splitlines()
        if BLENDER_RESULT_MARKER not in line
    ]
    return "\n".join(lines).strip()


def _truncate(text: str, limit: int = _MAX_OUTPUT_CHARS) -> str:
    """截断过长输出（保留尾部最新内容并标注）。"""
    if text is None:
        return ""
    text = str(text)
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    return f"...(前 {omitted} 字符已截断)...\n" + text[-limit:]


def _png_dimensions(data: bytes) -> tuple:
    """从 PNG 头部读取 (width, height)；非 PNG 返回 (0, 0)。"""
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n":
        width, height = struct.unpack(">II", data[16:24])
        return int(width), int(height)
    return 0, 0


def _decode_output(raw: Optional[bytes]) -> str:
    if not raw:
        return ""
    return raw.decode("utf-8", errors="replace")


def _normalize_timeout(value: Any) -> float:
    """规范化 timeout（非法 / ≤0 → 默认值，超过上限 → 上限）。"""
    if value is None or isinstance(value, bool):
        return _DEFAULT_TIMEOUT
    try:
        timeout = float(value)
    except (TypeError, ValueError):
        return _DEFAULT_TIMEOUT
    if timeout != timeout or timeout <= 0:  # NaN 防御
        return _DEFAULT_TIMEOUT
    return min(timeout, _MAX_TIMEOUT)


def _normalize_resolution(value: Any) -> str:
    """校验并规范化 ``WxH``；非法抛 ``ValueError``。"""
    text = str(value or "").strip()
    match = _RESOLUTION_RE.match(text)
    if not match:
        raise ValueError(f"resolution 格式应为 WxH（如 640x480），收到 {value!r}")
    width, height = int(match.group(1)), int(match.group(2))
    if width <= 0 or height <= 0:
        raise ValueError(f"resolution 宽高必须为正整数，收到 {value!r}")
    return f"{width}x{height}"


# ═══════════════════════════════════════════════════════════════
# 工具类
# ═══════════════════════════════════════════════════════════════


class BlenderFunc(Func):
    """无头 Blender（bpy）场景操作工具。"""

    name = "blender"

    @classmethod
    def to_tool_schema(cls):
        return build_blender_schema()

    @classmethod
    def display_params(cls, arguments: dict, max_len: int = 80) -> str:
        op = str(arguments.get("op") or "")
        if op == "exec":
            target = arguments.get("code_file") or ""
        else:
            target = arguments.get("blend") or arguments.get("output") or ""
        text = f"{op} {os.path.basename(str(target))}" if target else op
        if len(text) > max_len:
            text = text[: max_len - 3] + "..."
        return text

    def __init__(
        self,
        op: str,
        code_file: str = "",
        blend: str = "",
        output: str = "",
        engine: str = "",
        resolution: str = "",
        frame: Optional[int] = None,
        camera: str = "",
        timeout: Optional[float] = None,
    ):
        super().__init__()
        self.op = str(op or "").strip()
        self.code_file = "" if code_file is None else str(code_file).strip()
        self.blend = "" if blend is None else str(blend).strip()
        self.output = "" if output is None else str(output).strip()
        self.engine = "" if engine is None else str(engine).strip()
        self.resolution = "" if resolution is None else str(resolution).strip()
        self.frame = frame
        self.camera = "" if camera is None else str(camera).strip()
        self.timeout = timeout

    # ── 可注入点（测试可 monkeypatch） ────────────────────────

    @staticmethod
    def _resolve_binary() -> str:
        return _discover_blender_bin()

    def _model_supports_images(self) -> bool:
        try:
            from ..core.multimodal import is_multimodal_model

            model = getattr(getattr(self, "agent", None), "model", None)
            return bool(is_multimodal_model(model))
        except Exception:
            logger.debug("模型多模态判定失败（按不支持处理）", exc_info=True)
            return False

    # ── 执行 ─────────────────────────────────────────────────

    async def execute(self) -> str:
        self.result_blocks = None
        op = self.op
        error = self._validate_args()
        if error:
            return self._error_json(error)

        code_text = ""
        if op == "exec":
            code_text, code_error = self._resolve_code_file()
            if code_error:
                return self._error_json(code_error)

        blender_bin = self._resolve_binary()
        if not blender_bin:
            return self._error_json(
                "未找到 Blender 可执行文件：请安装 Blender，或在 chatrc.json 设置 "
                "blender_bin / 设置环境变量 BLENDER_BIN"
            )

        blend_path = ""
        if self.blend:
            blend_abs = os.path.abspath(os.path.expanduser(self.blend))
            if not os.path.isfile(blend_abs):
                return self._error_json(f"blend 文件不存在: {self.blend}")
            blend_path = _to_native_path(blend_abs)

        output_abs = ""
        output_native = ""
        if self.output:
            output_abs = os.path.abspath(os.path.expanduser(self.output))
            parent = os.path.dirname(output_abs)
            if parent:
                try:
                    os.makedirs(parent, exist_ok=True)
                except OSError as exc:
                    return self._error_json(f"无法创建输出目录 {parent}: {exc}")
            output_native = _to_native_path(output_abs)

        timeout = _normalize_timeout(self.timeout)
        tmpdir = tempfile.mkdtemp(prefix="deepseek_blender_")
        try:
            runner_path = os.path.join(tmpdir, "blender_runner.py")
            payload_path = os.path.join(tmpdir, "payload.json")
            try:
                with open(runner_path, "w", encoding="utf-8") as fh:
                    fh.write(RUNNER_SOURCE)
                payload: dict = {"op": op, "code": code_text, "output": output_native}
                if self.engine:
                    payload["engine"] = self.engine
                if self.resolution:
                    payload["resolution"] = self.resolution
                if self.frame is not None:
                    payload["frame"] = self.frame
                if self.camera:
                    payload["camera"] = self.camera
                with open(payload_path, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False)
            except OSError as exc:
                return self._error_json(f"写入 Blender 临时脚本失败: {exc}")

            cmd = _build_command(
                blender_bin,
                blend_path,
                _to_native_path(runner_path),
                _to_native_path(payload_path),
            )
            returncode, stdout_text, stderr_text, timed_out = await self._run_process(
                cmd, timeout,
            )
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

        if timed_out:
            return self._result_json(
                {
                    "op": op,
                    "error": f"Blender 执行超时（{timeout:g}s），已终止子进程",
                    "stdout": _truncate(_strip_runner_lines(stdout_text)),
                    "stderr": _truncate(stderr_text),
                }
            )

        parsed = _extract_runner_result(stdout_text)
        clean_stdout = _truncate(_strip_runner_lines(stdout_text))
        clean_stderr = _truncate(stderr_text)

        if parsed is None:
            return self._result_json(
                {
                    "op": op,
                    "returncode": returncode,
                    "error": "Blender 未返回结构化结果（引导脚本异常或 Blender 启动失败）",
                    "stdout": clean_stdout,
                    "stderr": clean_stderr,
                }
            )

        if not parsed.get("ok") or returncode not in (0, None):
            return self._result_json(
                {
                    "op": op,
                    "returncode": returncode,
                    "error": str(parsed.get("error") or "Blender 执行失败"),
                    "stdout": clean_stdout,
                    "stderr": clean_stderr,
                }
            )

        result = parsed.get("result") if isinstance(parsed.get("result"), dict) else {}
        if op == "info":
            return self._result_json(
                {
                    "op": "info",
                    "returncode": 0,
                    "info": result.get("info", {}),
                    "stderr": clean_stderr,
                }
            )
        if op == "exec":
            data = {
                "op": "exec",
                "code_file": self.code_file,
                "returncode": 0,
                "stdout": clean_stdout,
                "stderr": clean_stderr,
            }
            if self.output:
                data["output"] = self.output
            return self._result_json(data)
        if op == "render":
            return self._render_result(
                output_abs, clean_stdout, clean_stderr,
                str(result.get("device") or ""),
            )
        # op == "save"
        return self._result_json(
            {
                "op": "save",
                "returncode": 0,
                "output": self.output,
                "stdout": clean_stdout,
                "stderr": clean_stderr,
            }
        )

    # ── 内部辅助 ─────────────────────────────────────────────

    def _validate_args(self) -> str:
        """参数校验；返回错误文本（空串表示通过）。"""
        if self.op not in BLENDER_OPS:
            return f"未知 op: {self.op!r}（可选 {', '.join(BLENDER_OPS)}）"
        if self.op == "exec" and not self.code_file:
            return (
                "op=exec 需要 code_file（bpy Python 脚本文件路径；"
                "exec 只接受文件路径，不接受内联代码——请先用 write 写脚本文件）"
            )
        if self.op in ("render", "save") and not self.output:
            return f"op={self.op} 需要 output 路径"
        if self.engine and self.engine not in BLENDER_ENGINES:
            return (
                f"未知 engine: {self.engine!r}（可选 {', '.join(BLENDER_ENGINES)}）"
            )
        if self.resolution:
            try:
                self.resolution = _normalize_resolution(self.resolution)
            except ValueError as exc:
                return str(exc)
        if self.frame is not None:
            try:
                self.frame = int(self.frame)
            except (TypeError, ValueError):
                return f"frame 必须是整数，收到 {self.frame!r}"
        return ""

    def _resolve_code_file(self) -> tuple:
        """读取 op=exec 的 bpy 脚本文件；返回 ``(code_text, error)``。

        路径语义与其它文件工具一致：相对路径基于当前工作目录，``~`` 展开；
        以 ``utf-8-sig`` 读取（兼容 Windows BOM）；任何读取失败都返回可读错误。
        """
        path = os.path.abspath(os.path.expanduser(self.code_file))
        if not os.path.exists(path):
            return "", f"code_file 文件不存在: {self.code_file}"
        if not os.path.isfile(path):
            return "", f"code_file 不是普通文件: {self.code_file}"
        try:
            with open(path, "r", encoding="utf-8-sig") as fh:
                return fh.read(), ""
        except UnicodeDecodeError as exc:
            return "", f"code_file 不是合法的 UTF-8 文本: {self.code_file}: {exc}"
        except OSError as exc:
            return "", f"读取 code_file 失败: {self.code_file}: {exc}"

    async def _run_process(self, cmd: list, timeout: float):
        """启动子进程并等待完成；返回 (returncode, stdout, stderr, timed_out)。"""
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            return 1, "", f"启动 Blender 失败: {exc}", False
        try:
            raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            return proc.returncode, _decode_output(raw_out), _decode_output(raw_err), False
        except asyncio.TimeoutError:
            self._kill_process(proc)
            try:
                raw_out, raw_err = await proc.communicate()
            except Exception:
                raw_out, raw_err = b"", b""
            return None, _decode_output(raw_out), _decode_output(raw_err), True
        except asyncio.CancelledError:
            self._kill_process(proc)
            raise

    @staticmethod
    def _kill_process(proc) -> None:
        try:
            if proc.returncode is None:
                proc.kill()
        except ProcessLookupError:
            pass
        except Exception:
            logger.debug("终止 Blender 子进程失败", exc_info=True)

    def _render_result(
        self, output_abs: str, stdout_text: str, stderr_text: str,
        device: str = "",
    ) -> str:
        """render 成功：构造文本结果，并在模型支持图片时附渲染图片块。

        ``device`` 为引导脚本回传的渲染设备标签（``GPU:OPTIX`` / ``CPU``；
        EEVEE / WORKBENCH 等本身即 GPU 渲染的引擎为空串，不写入结果）。
        """
        data = {
            "op": "render",
            "returncode": 0,
            "output": self.output,
            "stdout": stdout_text,
            "stderr": stderr_text,
        }
        if device:
            data["device"] = device
        text = self._result_json(data)
        try:
            with open(output_abs, "rb") as fh:
                image_bytes = fh.read()
        except OSError:
            image_bytes = b""
        if not image_bytes:
            return text
        try:
            from ..core.attachments import attachment_image_block, save_image

            width, height = _png_dimensions(image_bytes)
            ref = save_image(
                image_bytes,
                "image/png",
                width=width,
                height=height,
                name=os.path.basename(output_abs),
            )
        except Exception:
            logger.debug("渲染图片附件保存失败", exc_info=True)
            return text
        if self._model_supports_images():
            self.result_blocks = [
                {"type": "text", "text": text},
                attachment_image_block(ref),
            ]
        return text

    def _error_json(self, message: str) -> str:
        return self._result_json({"op": self.op, "error": message})

    @staticmethod
    def _result_json(payload: dict) -> str:
        try:
            from .._unicode_text import sanitize_surrogates_deep

            payload = sanitize_surrogates_deep(payload)
        except Exception:
            logger.debug("sanitize_surrogates_deep 不可用，跳过", exc_info=True)
        return json.dumps(payload, ensure_ascii=False, default=str)


__all__ = [
    "BlenderFunc",
    "_discover_blender_bin",
    "_to_native_path",
    "_build_command",
    "_extract_runner_result",
    "_normalize_timeout",
    "_normalize_resolution",
]
