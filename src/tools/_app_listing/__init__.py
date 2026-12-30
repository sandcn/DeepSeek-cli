"""系统已安装 GUI 应用枚举能力（``bash_opt`` 的 ``op=list_app`` 实现层）。

职责划分：

  - 本模块：平台后端注册表 + 公共入口 :func:`list_installed_apps`（按平台
    后端枚举 → 统一过滤 / 去重 / 排序）；
  - ``windows`` / ``macos`` / ``linux``：各平台后端（相同契约：``supports()`` +
    ``list_apps() -> list[InstalledApp]``）。

返回值是 :class:`InstalledApp` 列表：

  - ``name``：应用显示名；
  - ``command``：可执行文件的**绝对路径**，采用当前平台的本地路径形态
    （原生 Windows ``C:\\…``、Cygwin ``/cygdrive/c/…``、MSYS2 ``/c/…``、
    macOS / Linux ``/…``）——可直接交给 bash 工具启动；
  - ``args``：默认启动参数（可为空串）；
  - ``category``：应用类别（英文标识：``browser`` / ``editor`` / ``terminal`` /
    ``file_manager`` / ``media`` / ``image`` / ``office`` / ``communication`` /
    ``development`` / ``game`` / ``other``，见 ``categories`` 模块）；
  - ``source``：来源（便于排查，如 ``start_menu`` / ``app_paths`` /
    ``start_apps`` / ``applications`` / ``desktop_entry``）。

统一语义（:func:`select_apps`）：

  - 丢弃名字为空、命令为空或命令不是绝对路径的条目；
  - 按 ``(command, args)`` 去重：同一程序既在开始菜单（友好名）又由注册表 /
    其它来源登记时保留**先到**的一条（平台后端按「友好名优先」的顺序产出）；
  - 给每条填充类别（``categories.classify_app``：``.desktop`` Categories 优先，
    否则名称 / 命令关键字启发式，都不命中归 ``other``）；
  - ``query`` 非空时按名称 / 命令子串过滤（忽略大小写）；
  - ``app_type`` 非空时按类别过滤（``all`` / 空 = 不过滤；``other`` = 未归入
    任何具体类别的应用；多个类别用逗号 / 分号 / 斜杠分隔取并集）；
  - 按名称（忽略大小写）排序，保证结果稳定。
"""

from __future__ import annotations

import logging
import re
import sys
import threading
from dataclasses import dataclass, replace
from typing import Callable, Iterable

from .categories import (
    CATEGORY_ALL,
    CATEGORY_OTHER,
    CATEGORIES,
    category_names,
    classify_app,
    parse_app_type,
)

logger = logging.getLogger(__name__)


class AppListingError(Exception):
    """枚举当前平台已安装应用失败（无可用后端 / 后端调用异常 / 参数非法）。"""


@dataclass(frozen=True)
class InstalledApp:
    """一个已安装的 GUI 应用（显示名 + 可执行文件绝对路径 + 类别）。

    Attributes:
        name: 应用显示名（开始菜单项名 / 包名 / .app 显示名 / .desktop Name）。
        command: 可执行文件绝对路径（当前平台本地路径形态，可直接交给 bash）。
        args: 默认启动参数（可为空串；含空格的参数已按需加引号）。
        source: 枚举来源标识（排查用）。
        category: 应用类别（标准类别名；空串表示尚未分类，由
            :func:`select_apps` 统一填充）。
        categories: 平台提供的原始类别线索（Linux ``.desktop`` 的
            ``Categories``；参与分类，不输出到结果）。
    """

    name: str
    command: str
    args: str = ""
    source: str = ""
    category: str = ""
    categories: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        """可序列化描述（空 args / source 不输出，避免结果里充斥空字段）。"""
        payload: dict = {"name": self.name, "command": self.command}
        if self.args:
            payload["args"] = self.args
        if self.category:
            payload["category"] = self.category
        if self.source:
            payload["source"] = self.source
        return payload


#: Windows 盘符路径（``C:\…`` / ``C:/…``）与 UNC（``\\server\share``）
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


def is_absolute_command(command: str) -> bool:
    """命令是否为绝对路径（POSIX ``/…``、Windows ``C:\\…`` 或 UNC）。"""
    text = str(command or "").strip()
    if not text:
        return False
    return text.startswith("/") or text.startswith("\\\\") or bool(
        _WINDOWS_DRIVE_RE.match(text))


def select_apps(apps: Iterable[InstalledApp], query: str = "",
                app_type: str = "") -> list[InstalledApp]:
    """过滤 / 分类 / 去重 / 排序已安装应用列表（纯函数，便于测试）。

    Args:
        apps: 后端产出的原始条目（可含重复、空名、相对命令）。
        query: 非空时只保留名称或命令包含该子串的条目（忽略大小写）。
        app_type: 非空时只保留对应类别的条目（``all`` / 空 = 不过滤；
            ``other`` = 未归入具体类别的；多个类别用逗号 / 分号 / 斜杠分隔）；
            未知类别名抛 :class:`AppListingError`。

    Returns:
        去重（按 ``(command, args)``，保留先到者）、已填充 ``category`` 并按
        名称排序的列表。
    """
    categories, error = parse_app_type(app_type)
    if error is not None:
        raise AppListingError(error)
    wanted = None if categories is None else {
        item.casefold() for item in categories}
    needle = str(query or "").strip().casefold()
    seen: set[tuple[str, str]] = set()
    selected: list[InstalledApp] = []
    for app in apps:
        if not isinstance(app, InstalledApp):
            continue
        name = str(app.name or "").strip()
        command = str(app.command or "").strip()
        args = str(app.args or "").strip()
        if not name or not is_absolute_command(command):
            continue
        key = (command.casefold(), args.casefold())
        if key in seen:
            continue
        seen.add(key)
        if needle and needle not in name.casefold() and needle not in command.casefold():
            continue
        category = str(app.category or "").strip() or classify_app(
            name, command, args, desktop_categories=app.categories)
        if wanted is not None and category.casefold() not in wanted:
            continue
        selected.append(replace(
            app, name=name, command=command, args=args,
            source=str(app.source or ""), category=category))
    selected.sort(key=lambda item: (item.name.casefold(), item.command.casefold()))
    return selected


# ── 平台后端注册表（与 _screenshot / _window_input 同一模式） ──

_BACKENDS: list = []
_LOCK = threading.RLock()
_BUILTINS_LOADED = False


def register_backend(backend, *, prepend: bool = False) -> Callable[[], None]:
    """注册平台应用枚举后端，返回幂等撤销函数。

    Args:
        backend: 需实现 ``name`` / ``supports()`` / ``list_apps()``。
        prepend: 是否插入到探测序列最前（自定义实现覆盖内置时使用）。
    """
    with _LOCK:
        if prepend:
            _BACKENDS.insert(0, backend)
        else:
            _BACKENDS.append(backend)

        def _undo() -> None:
            with _LOCK:
                if backend in _BACKENDS:
                    _BACKENDS.remove(backend)

        return _undo


def available_backends() -> list:
    """当前已注册的后端（含不支持当前平台的，按探测顺序）。"""
    _ensure_builtins()
    with _LOCK:
        return list(_BACKENDS)


def resolve_backend():
    """返回当前平台上第一个可用的后端（无则 None）。"""
    for backend in available_backends():
        try:
            if backend.supports():
                return backend
        except Exception:  # pragma: no cover - 后端探测异常不应中断
            logger.debug("应用枚举后端 %s 探测失败",
                         getattr(backend, "name", backend), exc_info=True)
    return None


def list_installed_apps(query: str = "", app_type: str = "") -> list[InstalledApp]:
    """枚举当前系统已安装的 GUI 应用（名称 + 可执行文件绝对路径 + 类别）。

    Args:
        query: 非空时按名称 / 命令子串过滤（忽略大小写）。
        app_type: 非空时按类别过滤（见 :func:`select_apps`）。

    Returns:
        经 :func:`select_apps` 过滤 / 分类 / 去重 / 排序后的应用列表。

    Raises:
        AppListingError: 参数非法、当前平台没有可用后端，或后端枚举失败。
    """
    categories, error = parse_app_type(app_type)
    if error is not None:
        raise AppListingError(error)
    backend = resolve_backend()
    if backend is None:
        raise AppListingError(
            f"当前平台（{sys.platform}）没有可用的已安装应用枚举后端"
            f"（支持 Windows / macOS / Linux）")
    try:
        apps = list(backend.list_apps())
    except AppListingError:
        raise
    except (OSError, ValueError, RuntimeError) as exc:
        raise AppListingError(
            f"枚举已安装应用失败（后端 {getattr(backend, 'name', '?')}）: {exc}"
        ) from exc
    return select_apps(apps, query=query, app_type=app_type)


def _ensure_builtins() -> None:
    """幂等注册内置后端（延迟导入，避免包初始化期的循环引用）。"""
    global _BUILTINS_LOADED
    with _LOCK:
        if _BUILTINS_LOADED:
            return
        _BUILTINS_LOADED = True
    from .linux import LinuxAppBackend
    from .macos import MacOSAppBackend
    from .windows import WindowsAppBackend

    for backend in (WindowsAppBackend(), MacOSAppBackend(), LinuxAppBackend()):
        register_backend(backend)


__all__ = [
    "AppListingError",
    "CATEGORIES",
    "CATEGORY_ALL",
    "CATEGORY_OTHER",
    "InstalledApp",
    "available_backends",
    "category_names",
    "is_absolute_command",
    "list_installed_apps",
    "register_backend",
    "resolve_backend",
    "select_apps",
]
