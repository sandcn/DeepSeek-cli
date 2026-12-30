"""Linux 已安装 GUI 应用枚举后端（解析 XDG ``.desktop`` 条目）。

扫描目录：``$XDG_DATA_DIRS``（默认 ``/usr/local/share:/usr/share``）与
``~/.local/share`` 下的 ``applications``，以及 Flatpak 导出目录（系统 + 用户）。

每个 ``.desktop``：

  - 只读 ``[Desktop Entry]`` 段；``Type`` 须为 ``Application``；
  - 跳过 ``NoDisplay=true`` / ``Hidden=true``（不在菜单里显示的项）与
    ``Terminal=true``（终端程序不是 GUI 应用）；
  - 显示名取 ``Name``（本地化键 ``Name[<lang>]`` 优先）；
  - ``Exec`` 按 shell 规则切分，去掉 ``%f`` / ``%U`` 等字段码与前导 ``env`` /
    ``VAR=值`` 赋值；首个词为绝对路径则校验存在，否则用 ``PATH`` 解析成绝对路径；
  - ``Categories`` 字段原样挂在条目上（``InstalledApp.categories``），供
    ``categories.classify_app`` 做类别映射（WebBrowser → browser 等）。
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import shutil
import sys

from . import InstalledApp

logger = logging.getLogger(__name__)

#: ``Exec`` 里的字段码（``%f`` / ``%U`` / ``%%`` 等）
_FIELD_CODE_RE = re.compile(r"%[fFuUdDnNickvm%]")
#: 前导环境变量赋值（``env VAR=值 cmd`` 形态）
_ENV_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def desktop_dirs() -> list[str]:
    """待扫描的 ``applications`` 目录（用户 / 系统 / Flatpak，去重保序）。"""
    home = os.path.expanduser("~")
    dirs: list[str] = [
        os.path.join(home, ".local", "share", "applications"),
        os.path.join(home, ".local", "share", "flatpak", "exports", "share", "applications"),
        "/var/lib/flatpak/exports/share/applications",
        "/usr/share/applications",
    ]
    data_dirs = os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    for base in data_dirs.split(":"):
        base = base.strip()
        if base:
            dirs.append(os.path.join(base, "applications"))
    unique: list[str] = []
    for item in dirs:
        if item not in unique:
            unique.append(item)
    return unique


def parse_desktop_entry(text: str) -> dict[str, str]:
    """解析 ``.desktop`` 的 ``[Desktop Entry]`` 段为键值字典（同名键保留首个）。"""
    entries: dict[str, str] = {}
    in_section = False
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_section = line == "[Desktop Entry]"
            continue
        if not in_section or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key and key not in entries:
            entries[key] = value.strip()
    return entries


def _locale_candidates() -> list[str]:
    """当前语言环境的候选本地化前缀（如 ``zh_CN.UTF-8`` → ``["zh_CN", "zh"]``）。"""
    candidates: list[str] = []
    for var in ("LC_ALL", "LC_MESSAGES", "LANG"):
        value = (os.environ.get(var) or "").strip()
        if not value:
            continue
        base = value.split(".", 1)[0]
        for part in (base, base.split("_", 1)[0]):
            if part and part not in ("C", "POSIX") and part not in candidates:
                candidates.append(part)
        break
    return candidates


def localized_value(entries: dict[str, str], key: str) -> str:
    """取本地化值：``key[<lang>]`` 优先，回退 ``key``。"""
    for locale in _locale_candidates():
        value = entries.get(f"{key}[{locale}]")
        if value:
            return value
    return entries.get(key, "")


def parse_exec(exec_line: str) -> tuple[str, str] | None:
    """解析 ``Exec`` 行为 ``(绝对路径命令, 参数串)``；无法解析返回 None。

    去掉字段码（``%f`` / ``%U`` …）、前导 ``env`` 与 ``VAR=值`` 赋值；命令不是
    绝对路径时用 ``PATH`` 解析为绝对路径，解析不到或文件不存在返回 None。
    """
    try:
        tokens = shlex.split(str(exec_line or ""), posix=True)
    except ValueError:
        return None
    cleaned: list[str] = []
    for token in tokens:
        value = _FIELD_CODE_RE.sub("", token).strip()
        if value:
            cleaned.append(value)
    while cleaned:
        head = cleaned[0]
        if head == "env" or _ENV_ASSIGNMENT_RE.match(head):
            cleaned.pop(0)
            continue
        break
    if not cleaned:
        return None
    command = cleaned[0]
    arguments = cleaned[1:]
    if os.path.isabs(command):
        if not os.path.isfile(command):
            return None
    else:
        resolved = shutil.which(command)
        if not resolved:
            return None
        command = os.path.abspath(resolved)
    return command, " ".join(shlex.quote(part) for part in arguments)


def desktop_entry_to_app(path: str) -> InstalledApp | None:
    """读取一个 ``.desktop`` 文件 → :class:`InstalledApp`（非 GUI 应用返回 None）。"""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            text = handle.read()
    except OSError:
        return None
    entries = parse_desktop_entry(text)
    if entries.get("Type", "Application") != "Application":
        return None
    for skip_key in ("NoDisplay", "Hidden", "Terminal"):
        if entries.get(skip_key, "").strip().lower() == "true":
            return None
    name = localized_value(entries, "Name").strip()
    if not name:
        return None
    parsed = parse_exec(entries.get("Exec", ""))
    if parsed is None:
        return None
    command, args = parsed
    raw_categories = entries.get("Categories", "")
    categories = tuple(
        part.strip() for part in raw_categories.split(";") if part.strip())
    return InstalledApp(
        name=name, command=command, args=args, source="desktop_entry",
        categories=categories)


class LinuxAppBackend:
    """Linux 平台应用枚举后端。"""

    name = "linux"

    def supports(self) -> bool:
        platform = (sys.platform or "").lower()
        if platform.startswith(("darwin", "cygwin", "msys", "win")):
            return False
        return os.name == "posix"

    def list_apps(self) -> list[InstalledApp]:
        apps: list[InstalledApp] = []
        for root in desktop_dirs():
            if not os.path.isdir(root):
                continue
            for dirpath, _subdirs, files in os.walk(root):
                for filename in sorted(files):
                    if not filename.endswith(".desktop"):
                        continue
                    try:
                        app = desktop_entry_to_app(os.path.join(dirpath, filename))
                    except Exception:  # noqa: BLE001 - 单个条目异常不影响其余
                        logger.debug("解析 .desktop 失败: %s", filename, exc_info=True)
                        continue
                    if app is not None:
                        apps.append(app)
        return apps


__all__ = [
    "LinuxAppBackend",
    "desktop_dirs",
    "desktop_entry_to_app",
    "localized_value",
    "parse_desktop_entry",
    "parse_exec",
]
