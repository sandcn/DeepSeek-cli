"""Windows 已安装 GUI 应用枚举后端（原生 Windows / Cygwin / MSYS2 通用）。

三个来源合并（按「友好名优先」的顺序产出，供 :func:`select_apps` 去重）：

1. **开始菜单快捷方式**（``*.lnk``，全局 + 当前用户）——经 COM
   ``IShellLinkW`` 直接解析目标路径与参数（``ctypes`` 调 ``ole32.dll``，
   不启动外部进程；实测 180 个快捷方式约 0.5 秒），只保留目标为真实存在
   的 ``.exe`` / ``.com`` 的条目（``.msc`` / ``.ico`` / 文档快捷方式丢弃）；
2. **打包应用**（UWP / MSIX）——PowerShell ``Get-StartApps`` 中带 ``!`` 的
   AppID（如 ``Microsoft.WindowsCalculator_…!App``）无法给出 exe，用
   ``explorer.exe`` + 参数 ``shell:AppsFolder\\<AppID>`` 启动（``explorer.exe``
   为绝对路径）；结果带 TTL 缓存（单次 PowerShell 调用约 4 秒）；
3. **注册表 App Paths**（HKLM / HKLM WOW6432Node / HKCU）——没有开始菜单
   快捷方式的程序（如 ``chrome.exe``）的登记路径，子键名去掉 ``.exe`` 作名。

路径形态：``command`` 输出为**当前平台可直接执行的本地绝对路径**——原生
Windows 为 ``C:\\…``，Cygwin 为 ``/cygdrive/c/…``，MSYS2 为 ``/c/…``（COM /
注册表读到的始终是 Windows 盘符路径，按平台转换）。

本模块不主动安装任何东西；来源不可用（COM 失败 / 无 PowerShell / 注册表
打不开）时该来源静默跳过（记 debug 日志），其余来源照常返回。
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid

from . import InstalledApp
from .._screenshot.winapi import is_windows_platform, load_library

logger = logging.getLogger(__name__)

#: 视为可启动 GUI 程序的目标扩展名（其余目标如 .msc / .ico / .url 丢弃）
_LAUNCHABLE_EXTS: tuple[str, ...] = (".exe", ".com")

#: PowerShell ``Get-StartApps`` 结果缓存存活时间（秒）——该命令约 4 秒，
#: 同一会话里连续 list_app 不必每次重跑
_START_APPS_TTL_SECONDS: float = 60.0
#: PowerShell 调用超时（秒）
_START_APPS_TIMEOUT_SECONDS: float = 20.0

_start_apps_lock = threading.Lock()
_start_apps_cache: tuple[float, list[dict]] = (0.0, [])

# ── 路径转换（Windows 盘符路径 ↔ 当前平台本地路径） ──────────

_WINDOWS_DRIVE_FULL_RE = re.compile(r"^([A-Za-z]):[\\/](.*)$")
_POSIX_DRIVE_RE = re.compile(r"^/(?:cygdrive/)?([A-Za-z])(?:/(.*))?$")
_ENV_TOKEN_RE = re.compile(r"%([^%]+)%")


def _current_platform() -> str:
    """当前平台标识（``sys.platform`` 小写；Cygwin 为 ``cygwin``、MSYS 为 ``msys``）。"""
    return (sys.platform or "").lower()


def windows_to_local_path(path: str, platform: str | None = None) -> str:
    """把 Windows 盘符路径转成本平台可直接执行的绝对路径（纯函数）。

    - 原生 Windows（平台非 cygwin/msys）：原样返回（去掉首尾空白与引号）；
    - Cygwin：``C:\\Program Files\\a.exe`` → ``/cygdrive/c/Program Files/a.exe``；
    - MSYS2：``C:\\a.exe`` → ``/c/a.exe``；
    - 非盘符路径（UNC / 已是本地路径）：原样返回。
    """
    text = str(path or "").strip().strip('"').strip()
    if not text:
        return ""
    platform = (platform if platform is not None else _current_platform()).lower()
    match = _WINDOWS_DRIVE_FULL_RE.match(text.replace("/", "\\"))
    if not match:
        return text
    drive, rest = match.group(1).lower(), match.group(2).replace("\\", "/")
    if platform.startswith("cygwin"):
        return f"/cygdrive/{drive}/{rest}" if rest else f"/cygdrive/{drive}"
    if platform.startswith("msys"):
        return f"/{drive}/{rest}" if rest else f"/{drive}"
    return text


def local_to_windows_path(path: str) -> str:
    """把本地路径转成 Windows 路径（供 COM ``IPersistFile::Load`` 使用）。

    Cygwin ``/cygdrive/c/a.lnk`` / MSYS2 ``/c/a.lnk`` → ``C:\\a.lnk``；
    原生 Windows 路径原样返回。
    """
    text = str(path or "")
    match = _POSIX_DRIVE_RE.match(text)
    if match:
        drive, rest = match.group(1).upper(), (match.group(2) or "").replace("/", "\\")
        return f"{drive}:\\{rest}" if rest else f"{drive}:\\"
    return text


def expand_windows_env(text: str) -> str:
    """展开 ``%VAR%`` 形式的环境变量（未定义的保持原样）。"""
    def _replace(match: re.Match) -> str:
        name = match.group(1)
        value = os.environ.get(name)
        return value if value is not None else match.group(0)

    return _ENV_TOKEN_RE.sub(_replace, str(text or ""))


# ── COM：IShellLinkW 解析 .lnk ──────────────────────────────

_CLSID_SHELL_LINK = "00021401-0000-0000-C000-000000000046"
_IID_ISHELL_LINK_W = "000214F9-0000-0000-C000-000000000046"
_IID_IPERSIST_FILE = "0000010b-0000-0000-C000-000000000046"
_CLSCTX_INPROC_SERVER = 0x1
_COINIT_APARTMENTTHREADED = 0x2
_RPC_E_CHANGED_MODE = -2147417850  # 0x80010106（线程已按其它模式初始化 COM）
#: IShellLinkW 虚表序号（IUnknown 0-2；IShellLinkW: GetPath=3、GetIDList=4、
#: SetIDList=5、GetDescription=6、SetDescription=7、GetWorkingDirectory=8、
#: SetWorkingDirectory=9、GetArguments=10）
_VT_GET_PATH = 3
_VT_GET_ARGUMENTS = 10
#: IPersistFile 虚表序号（IUnknown 0-2、GetClassID=3、IsDirty=4、Load=5）
_VT_RELEASE = 2
_VT_PERSIST_LOAD = 5
#: IShellLinkW::GetPath 标志：取快捷方式里未经解析的原始路径
_SLGP_RAWPATH = 4

_FUNC_TYPE = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _FILETIME(ctypes.Structure):
    _fields_ = [("lo", ctypes.c_uint32), ("hi", ctypes.c_uint32)]


class _Win32FindDataW(ctypes.Structure):
    """``WIN32_FIND_DATAW``（``IShellLinkW::GetPath`` 的可选 out 参数）。"""

    _fields_ = [
        ("dwFileAttributes", ctypes.c_uint32),
        ("ftCreationTime", _FILETIME),
        ("ftLastAccessTime", _FILETIME),
        ("ftLastWriteTime", _FILETIME),
        ("nFileSizeHigh", ctypes.c_uint32),
        ("nFileSizeLow", ctypes.c_uint32),
        ("dwReserved0", ctypes.c_uint32),
        ("dwReserved1", ctypes.c_uint32),
        ("cFileName", ctypes.c_wchar * 260),
        ("cAlternateFileName", ctypes.c_wchar * 14),
    ]


def _guid(text: str) -> _GUID:
    value = _GUID()
    ctypes.memmove(ctypes.byref(value), uuid.UUID(text).bytes_le, 16)
    return value


def _vtable_method(interface: int, index: int, restype, *argtypes):
    """取 COM 接口裸指针虚表第 ``index`` 个函数并绑定原型（首参为 this）。"""
    table = ctypes.cast(
        interface, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return _FUNC_TYPE(restype, ctypes.c_void_p, *argtypes)(table[index])


class _ShellLinkReader:
    """复用一个 ``IShellLinkW`` 实例逐个解析 ``.lnk``（须在同一线程内使用）。

    用法::

        reader = _ShellLinkReader()
        reader.open()
        try:
            target, args = reader.resolve(local_lnk_path)
        finally:
            reader.close()
    """

    def __init__(self) -> None:
        self._link: int | None = None
        self._co_initialized = False

    def open(self) -> None:
        """初始化 COM（当前线程）并创建 IShellLinkW 实例；失败抛异常。"""
        ole32 = load_library("ole32.dll")
        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        ole32.CoInitializeEx.restype = ctypes.c_int32
        hr = ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)
        if hr >= 0:
            self._co_initialized = True
        elif hr != _RPC_E_CHANGED_MODE:
            raise OSError(f"CoInitializeEx 失败: 0x{hr & 0xFFFFFFFF:08X}")
        ole32.CoCreateInstance.argtypes = [
            ctypes.POINTER(_GUID), ctypes.c_void_p, ctypes.c_uint32,
            ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p),
        ]
        ole32.CoCreateInstance.restype = ctypes.c_int32
        instance = ctypes.c_void_p()
        hr = ole32.CoCreateInstance(
            ctypes.byref(_guid(_CLSID_SHELL_LINK)), None, _CLSCTX_INPROC_SERVER,
            ctypes.byref(_guid(_IID_ISHELL_LINK_W)), ctypes.byref(instance),
        )
        if hr != 0 or not instance.value:
            if self._co_initialized:
                ole32.CoUninitialize()
                self._co_initialized = False
            raise OSError(f"CoCreateInstance(ShellLink) 失败: 0x{hr & 0xFFFFFFFF:08X}")
        self._link = int(instance.value)

    def close(self) -> None:
        """释放 IShellLinkW 并（若本线程初始化过 COM）反初始化。"""
        link, self._link = self._link, None
        if link:
            try:
                _vtable_method(link, _VT_RELEASE, ctypes.c_uint32)(link)
            except Exception:  # pragma: no cover - 释放失败不影响结果
                logger.debug("IShellLinkW::Release 失败", exc_info=True)
        if self._co_initialized:
            self._co_initialized = False
            try:
                ole32 = load_library("ole32.dll")
                ole32.CoUninitialize.argtypes = []
                ole32.CoUninitialize.restype = None
                ole32.CoUninitialize()
            except Exception:  # pragma: no cover
                logger.debug("CoUninitialize 失败", exc_info=True)

    def _get_path(self, flags: int) -> str:
        method = _vtable_method(
            self._link, _VT_GET_PATH, ctypes.c_int32,
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
        buf = ctypes.create_unicode_buffer(1024)
        find_data = _Win32FindDataW()
        hr = method(self._link, ctypes.cast(buf, ctypes.c_void_p), 1024,
                    ctypes.byref(find_data), flags)
        return buf.value if hr == 0 else ""

    def _get_arguments(self) -> str:
        method = _vtable_method(
            self._link, _VT_GET_ARGUMENTS, ctypes.c_int32,
            ctypes.c_void_p, ctypes.c_int)
        buf = ctypes.create_unicode_buffer(2048)
        hr = method(self._link, ctypes.cast(buf, ctypes.c_void_p), 2048)
        return buf.value.strip() if hr == 0 else ""

    def resolve(self, lnk_path: str) -> tuple[str, str] | None:
        """解析一个 ``.lnk``，返回 ``(目标 Windows 路径, 参数)``；失败返回 None。

        目标路径已展开 ``%VAR%`` 环境变量；``GetPath`` 先用原始路径
        （``SLGP_RAWPATH``，实测对含环境变量的快捷方式才是正确目标），
        再尝试解析后的路径。
        """
        if not self._link:
            return None
        persist = ctypes.c_void_p()
        query_interface = _vtable_method(
            self._link, 0, ctypes.c_int32,
            ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))
        hr = query_interface(
            self._link, ctypes.byref(_guid(_IID_IPERSIST_FILE)),
            ctypes.byref(persist))
        if hr != 0 or not persist.value:
            return None
        persist_ptr = int(persist.value)
        try:
            load = _vtable_method(
                persist_ptr, _VT_PERSIST_LOAD, ctypes.c_int32,
                ctypes.c_wchar_p, ctypes.c_uint32)
            if load(persist_ptr, local_to_windows_path(lnk_path), 0) != 0:
                return None
            target = ""
            for flags in (_SLGP_RAWPATH, 0):
                raw = self._get_path(flags)
                if not raw:
                    continue
                expanded = expand_windows_env(raw)
                if os.path.isfile(windows_to_local_path(expanded)):
                    target = expanded
                    break
                if not target:
                    target = expanded
            if not target:
                return None
            return target, self._get_arguments()
        finally:
            try:
                _vtable_method(
                    persist_ptr, _VT_RELEASE, ctypes.c_uint32)(persist_ptr)
            except Exception:  # pragma: no cover
                logger.debug("IPersistFile::Release 失败", exc_info=True)


# ── 来源 1：开始菜单快捷方式 ────────────────────────────────

def start_menu_dirs() -> list[str]:
    """开始菜单 Programs 目录（全局 + 当前用户），转成当前平台本地路径。"""
    platform = _current_platform()
    raw: list[str] = []
    program_data = os.environ.get("ProgramData") or ""
    appdata = os.environ.get("APPDATA") or ""
    if program_data:
        raw.append(program_data.rstrip("\\/") + r"\Microsoft\Windows\Start Menu\Programs")
    if appdata:
        raw.append(appdata.rstrip("\\/") + r"\Microsoft\Windows\Start Menu\Programs")
    if not raw:
        raw.append(os.path.join(
            os.path.expanduser("~"), "AppData", "Roaming", "Microsoft",
            "Windows", "Start Menu", "Programs"))
    dirs: list[str] = []
    for item in raw:
        local = windows_to_local_path(item, platform)
        if local and local not in dirs:
            dirs.append(local)
    return dirs


def iter_shortcut_files(dirs: list[str]):
    """递归产出目录下全部 ``.lnk`` 文件（按文件名排序，结果稳定）。"""
    for root in dirs:
        if not os.path.isdir(root):
            continue
        for dirpath, _subdirs, files in os.walk(root):
            for filename in sorted(files):
                if filename.lower().endswith(".lnk"):
                    yield os.path.join(dirpath, filename)


def _shortcut_apps() -> list[InstalledApp]:
    """解析开始菜单快捷方式 → 已安装应用（目标须为真实存在的 .exe / .com）。"""
    files = list(iter_shortcut_files(start_menu_dirs()))
    if not files:
        return []
    reader = _ShellLinkReader()
    try:
        reader.open()
    except Exception as exc:  # noqa: BLE001 - 来源不可用时跳过
        logger.debug("ShellLink COM 初始化失败，跳过开始菜单来源: %s", exc)
        return []
    apps: list[InstalledApp] = []
    try:
        for local in files:
            try:
                resolved = reader.resolve(local)
            except Exception:  # noqa: BLE001 - 单个快捷方式异常不影响其余
                logger.debug("解析快捷方式失败: %s", local, exc_info=True)
                continue
            if resolved is None:
                continue
            target, args = resolved
            command = windows_to_local_path(target)
            if os.path.splitext(command)[1].lower() not in _LAUNCHABLE_EXTS:
                continue
            if not os.path.isfile(command):
                continue
            name = os.path.splitext(os.path.basename(local))[0].strip()
            if not name:
                continue
            apps.append(InstalledApp(
                name=name, command=command, args=args, source="start_menu"))
    finally:
        reader.close()
    return apps


# ── 来源 2：打包应用（Get-StartApps） ────────────────────────

def clear_start_apps_cache() -> None:
    """清空 ``Get-StartApps`` 缓存（测试 / 需要绝对新鲜结果时调用）。"""
    global _start_apps_cache
    with _start_apps_lock:
        _start_apps_cache = (0.0, [])


def _powershell_exe() -> str | None:
    """powershell.exe 绝对路径（PATH 优先，回退 SystemRoot 下的固定位置）。"""
    found = shutil.which("powershell.exe")
    if found:
        return found
    system_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    candidate = windows_to_local_path(
        system_root.rstrip("\\/")
        + r"\System32\WindowsPowerShell\v1.0\powershell.exe")
    return candidate if os.path.isfile(candidate) else None


def _explorer_exe() -> str | None:
    """explorer.exe 绝对路径（启动 ``shell:AppsFolder\\…`` 打包应用用）。"""
    found = shutil.which("explorer.exe")
    if found:
        return found
    system_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    candidate = windows_to_local_path(system_root.rstrip("\\/") + r"\explorer.exe")
    return candidate if os.path.isfile(candidate) else None


#: 强制 UTF-8 输出并以数组形态序列化（单个条目时 ConvertTo-Json 默认输出对象）
_START_APPS_SCRIPT = (
    "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
    "ConvertTo-Json -InputObject @(Get-StartApps) -Compress"
)


def query_start_apps(timeout: float | None = None) -> list[dict]:
    """执行 PowerShell ``Get-StartApps``，返回 ``[{"name","appid"}]``（失败返回 []）。"""
    exe = _powershell_exe()
    if not exe:
        logger.debug("未找到 powershell.exe，跳过打包应用来源")
        return []
    limit = _START_APPS_TIMEOUT_SECONDS if timeout is None else float(timeout)
    try:
        completed = subprocess.run(
            [exe, "-NoProfile", "-NonInteractive", "-Command", _START_APPS_SCRIPT],
            capture_output=True, timeout=limit,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("Get-StartApps 调用失败: %s", exc)
        return []
    if completed.returncode != 0:
        logger.debug("Get-StartApps 返回非零: %s", completed.returncode)
        return []
    text = completed.stdout.decode("utf-8", errors="replace").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except ValueError:
        logger.debug("Get-StartApps 输出不是合法 JSON")
        return []
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return []
    entries: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Name") or item.get("name") or "").strip()
        appid = str(item.get("AppID") or item.get("appid") or "").strip()
        if name and appid:
            entries.append({"name": name, "appid": appid})
    return entries


def get_start_apps(use_cache: bool = True) -> list[dict]:
    """带 TTL 缓存的 :func:`query_start_apps`（成功结果才缓存）。"""
    global _start_apps_cache
    if use_cache:
        with _start_apps_lock:
            stamp, cached = _start_apps_cache
            if stamp and time.monotonic() - stamp <= _START_APPS_TTL_SECONDS:
                return list(cached)
    entries = query_start_apps()
    if entries:
        with _start_apps_lock:
            _start_apps_cache = (time.monotonic(), list(entries))
    return entries


def _start_apps_apps() -> list[InstalledApp]:
    """打包应用（AppID 含 ``!``）→ explorer.exe + ``shell:AppsFolder\\<AppID>``。"""
    explorer = _explorer_exe()
    if not explorer:
        return []
    apps: list[InstalledApp] = []
    for item in get_start_apps():
        appid = str(item.get("appid") or "").strip()
        name = str(item.get("name") or "").strip()
        if not appid or "!" not in appid or not name:
            continue
        apps.append(InstalledApp(
            name=name, command=explorer,
            args=f"shell:AppsFolder\\{appid}", source="start_apps"))
    return apps


# ── 来源 3：注册表 App Paths（ctypes advapi32；Cygwin 无 winreg） ──

_HKEY_LOCAL_MACHINE = 0x80000002
_HKEY_CURRENT_USER = 0x80000001
_KEY_READ = 0x20019
_APP_PATHS_SUBKEYS: tuple[tuple[int, str], ...] = (
    (_HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"),
    (_HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths"),
    (_HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"),
)


def _open_registry(advapi32, root, subkey: str):
    """打开注册表子键，返回 ``c_void_p`` 句柄（失败返回 None）。

    ``root`` 可以是预定义根键常量（int）或已打开父键的句柄值（int）。
    """
    handle = ctypes.c_void_p()
    rc = advapi32.RegOpenKeyExW(
        ctypes.c_void_p(int(root)), subkey, 0, _KEY_READ, ctypes.byref(handle))
    if rc != 0 or not handle.value:
        return None
    return handle


def _close_registry(advapi32, handle) -> None:
    """关闭注册表键句柄（``None`` 忽略）。"""
    if handle is not None and handle.value:
        advapi32.RegCloseKey(handle)


def _query_default_string(advapi32, parent, child: str) -> str:
    """读取子键默认值（REG_SZ / REG_EXPAND_SZ 文本；失败返回空串）。"""
    handle = _open_registry(advapi32, parent, child)
    if handle is None:
        return ""
    try:
        size = ctypes.c_uint32(0)
        rc = advapi32.RegQueryValueExW(
            handle, None, None, None, None, ctypes.byref(size))
        if rc != 0 or not size.value:
            return ""
        buf = ctypes.create_unicode_buffer(size.value // 2 + 1)
        rc = advapi32.RegQueryValueExW(
            handle, None, None, None, buf, ctypes.byref(size))
        return buf.value if rc == 0 else ""
    finally:
        _close_registry(advapi32, handle)


def _enum_registry_app_paths(advapi32, root: int, subkey: str) -> list[tuple[str, str]]:
    """枚举一个 App Paths 键：``[(子键名, 默认值)]``。"""
    handle = _open_registry(advapi32, root, subkey)
    if handle is None:
        return []
    results: list[tuple[str, str]] = []
    try:
        index = 0
        while True:
            name_buf = ctypes.create_unicode_buffer(512)
            name_size = ctypes.c_uint32(512)
            rc = advapi32.RegEnumKeyExW(
                handle, index, name_buf, ctypes.byref(name_size),
                None, None, None, None)
            if rc != 0:
                break
            index += 1
            if not name_buf.value:
                continue
            value = _query_default_string(advapi32, handle.value, name_buf.value)
            results.append((name_buf.value, value))
    finally:
        _close_registry(advapi32, handle)
    return results


def _clean_registry_target(value: str) -> str:
    """注册表登记的可执行文件路径整形：去引号 / 空白 + 展开 ``%VAR%``。"""
    return expand_windows_env(str(value or "").strip().strip('"').strip())


def _app_paths_apps() -> list[InstalledApp]:
    """注册表 App Paths → 已安装应用（只保留真实存在的 .exe / .com）。"""
    try:
        advapi32 = load_library("advapi32.dll")
    except Exception as exc:  # noqa: BLE001
        logger.debug("加载 advapi32 失败，跳过 App Paths 来源: %s", exc)
        return []
    advapi32.RegOpenKeyExW.argtypes = [
        ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.RegOpenKeyExW.restype = ctypes.c_int32
    advapi32.RegEnumKeyExW.argtypes = [
        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p,
    ]
    advapi32.RegEnumKeyExW.restype = ctypes.c_int32
    advapi32.RegQueryValueExW.argtypes = [
        ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    advapi32.RegQueryValueExW.restype = ctypes.c_int32
    advapi32.RegCloseKey.argtypes = [ctypes.c_void_p]
    advapi32.RegCloseKey.restype = ctypes.c_int32

    apps: list[InstalledApp] = []
    for root, subkey in _APP_PATHS_SUBKEYS:
        for entry_name, value in _enum_registry_app_paths(advapi32, root, subkey):
            target = _clean_registry_target(value)
            if not target:
                continue
            command = windows_to_local_path(target)
            if os.path.splitext(command)[1].lower() not in _LAUNCHABLE_EXTS:
                continue
            if not os.path.isfile(command):
                continue
            name = os.path.splitext(entry_name.strip())[0].strip()
            if not name:
                name = os.path.splitext(os.path.basename(command))[0]
            apps.append(InstalledApp(name=name, command=command, source="app_paths"))
    return apps


class WindowsAppBackend:
    """Windows 平台应用枚举后端。"""

    name = "windows"

    def supports(self) -> bool:
        return is_windows_platform()

    def list_apps(self) -> list[InstalledApp]:
        """合并三个来源（开始菜单 → 打包应用 → 注册表 App Paths）。

        注册表 App Paths 里的条目若指向**已由前两个来源覆盖**的可执行文件
        （如开始菜单的「Google Chrome」已指向 chrome.exe），不再重复输出——
        否则同一程序会以友好名（开始菜单）与注册表键名（``chrome``）各出现
        一次；开始菜单内部同 exe 不同参数（多配置快捷方式）仍全部保留。
        """
        apps: list[InstalledApp] = list(_shortcut_apps())
        apps.extend(_start_apps_apps())
        covered = {app.command.casefold() for app in apps}
        apps.extend(
            app for app in _app_paths_apps()
            if app.command.casefold() not in covered)
        return apps


__all__ = [
    "WindowsAppBackend",
    "clear_start_apps_cache",
    "expand_windows_env",
    "get_start_apps",
    "iter_shortcut_files",
    "local_to_windows_path",
    "query_start_apps",
    "start_menu_dirs",
    "windows_to_local_path",
]
