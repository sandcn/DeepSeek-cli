"""macOS 已安装 GUI 应用枚举后端（扫描 ``.app`` 包读取 Info.plist）。

扫描目录：``/Applications``、``/System/Applications``（各含一层子目录，
如 ``Utilities``）与 ``~/Applications``；不进入 ``.app`` 包内部。

每个 ``.app``：

  - 显示名取 ``Info.plist`` 的 ``CFBundleDisplayName`` / ``CFBundleName``，
    缺省用包文件名（去掉 ``.app``）；
  - 可执行文件为 ``Contents/MacOS/<CFBundleExecutable>``（绝对路径）；
  - 包里找不到可执行文件时回退 ``/usr/bin/open <app 绝对路径>``。
"""

from __future__ import annotations

import logging
import os
import plistlib
import shlex
import sys

from . import InstalledApp

logger = logging.getLogger(__name__)

#: 系统级应用目录（``/Applications/Utilities`` 等一层子目录由 :func:`iter_app_bundles` 展开）
_SYSTEM_APP_DIRS: tuple[str, ...] = (
    "/Applications",
    "/Applications/Utilities",
    "/System/Applications",
    "/System/Applications/Utilities",
)
#: 回退启动器（包里无 MacOS 可执行文件时用 ``open <app>``）
_OPEN_COMMAND = "/usr/bin/open"


def app_dirs() -> list[str]:
    """待扫描的应用目录（系统 + 当前用户，去重保序）。"""
    dirs = list(_SYSTEM_APP_DIRS)
    user_dir = os.path.join(os.path.expanduser("~"), "Applications")
    if user_dir not in dirs:
        dirs.append(user_dir)
    return dirs


def iter_app_bundles(dirs: list[str], *, max_depth: int = 2) -> list[str]:
    """递归列出目录下的 ``.app`` 包路径（深度受限，不进入 ``.app`` 内部）。"""
    bundles: list[str] = []
    seen: set[str] = set()

    def _walk(path: str, depth: int) -> None:
        if depth > max_depth or not os.path.isdir(path):
            return
        try:
            names = sorted(os.listdir(path))
        except OSError:
            return
        for name in names:
            if name.startswith("."):
                continue
            full = os.path.join(path, name)
            if not os.path.isdir(full):
                continue
            if name.lower().endswith(".app"):
                if full not in seen:
                    seen.add(full)
                    bundles.append(full)
                continue
            _walk(full, depth + 1)

    for root in dirs:
        _walk(root, 0)
    return bundles


def read_bundle_info(bundle_path: str) -> tuple[str, str]:
    """读取 ``.app`` 的 ``(显示名, 可执行文件绝对路径或空串)``。"""
    stem = os.path.splitext(os.path.basename(bundle_path.rstrip("/")))[0] or "app"
    info: dict = {}
    info_path = os.path.join(bundle_path, "Contents", "Info.plist")
    try:
        with open(info_path, "rb") as handle:
            loaded = plistlib.load(handle)
        if isinstance(loaded, dict):
            info = loaded
    except (OSError, ValueError, plistlib.InvalidFileException) as exc:
        logger.debug("读取 Info.plist 失败: %s (%s)", info_path, exc)
    name = str(info.get("CFBundleDisplayName") or info.get("CFBundleName") or stem).strip()
    if not name:
        name = stem
    executable_name = str(info.get("CFBundleExecutable") or "").strip()
    executable = ""
    if executable_name:
        candidate = os.path.join(bundle_path, "Contents", "MacOS", executable_name)
        if os.path.isfile(candidate):
            executable = candidate
    return name, executable


def bundle_to_app(bundle_path: str) -> InstalledApp | None:
    """``.app`` 包 → :class:`InstalledApp`（无可用启动方式时返回 None）。"""
    name, executable = read_bundle_info(bundle_path)
    if executable:
        return InstalledApp(name=name, command=executable, source="applications")
    if os.path.isfile(_OPEN_COMMAND):
        return InstalledApp(
            name=name, command=_OPEN_COMMAND,
            args=shlex.quote(bundle_path), source="applications")
    return None


class MacOSAppBackend:
    """macOS 平台应用枚举后端。"""

    name = "macos"

    def supports(self) -> bool:
        return sys.platform == "darwin"

    def list_apps(self) -> list[InstalledApp]:
        apps: list[InstalledApp] = []
        for bundle in iter_app_bundles(app_dirs()):
            try:
                app = bundle_to_app(bundle)
            except Exception:  # noqa: BLE001 - 单个包异常不影响其余
                logger.debug("解析 .app 失败: %s", bundle, exc_info=True)
                continue
            if app is not None:
                apps.append(app)
        return apps


__all__ = [
    "MacOSAppBackend",
    "app_dirs",
    "bundle_to_app",
    "iter_app_bundles",
    "read_bundle_info",
]
