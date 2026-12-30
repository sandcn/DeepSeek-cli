"""硬件环境信息 — 跨平台检测 CPU / GPU / 内存 / 硬盘 / 屏幕。

用于系统提示词「当前执行环境」章节（``env_info.build_environment_info``），
向模型声明当前机器的算力与资源边界（CPU 型号与核心数、GPU 型号、物理内存
总量、磁盘容量、屏幕分辨率），使其规划任务时按宿主能力给命令与参数
（编译并行度、可用内存、可写磁盘空间、是否有图形显示器及分辨率大小）。

跨平台检测策略（不引入新依赖；psutil 仅作为可选兜底）：

  - CPU   ：/proc/cpuinfo（Linux / Cygwin / Termux）→ macOS ``sysctl`` →
            Windows 注册表（原生 ``winreg``；Cygwin 走 ``/proc/registry``）→
            ``platform.processor()`` 兜底；逻辑核 ``os.cpu_count()``。
  - GPU   ：Windows / Cygwin 显示适配器注册表（DriverDesc，回退 nvidia-smi）
            → macOS ``system_profiler SPDisplaysDataType`` → Linux ``lspci -mm``
            → ``nvidia-smi`` → /sys/class/drm 厂商兜底。
  - 内存  ：/proc/meminfo（MemTotal）→ Windows ``GlobalMemoryStatusEx`` →
            macOS ``sysctl hw.memsize`` → ``os.sysconf`` 兜底。
  - 硬盘  ：标准库 ``shutil.disk_usage``（系统盘 / 根挂载点），全平台通用。
  - 屏幕  ：Windows / Cygwin ``user32.GetSystemMetrics``（主屏像素 + 显示器
            数量）→ macOS ``system_profiler`` → Linux ``xrandr`` / Wayland
            ``wlr-randr`` / DRM modes 兜底。无图形会话（SSH / 无头）返回
            ``unknown``。

检测结果进程内缓存一次（硬件规格在运行期内视为静态），避免每次构建系统
提示词都重复读文件 / 起子进程；``clear_cache`` 供测试隔离使用。
"""

from __future__ import annotations

import ctypes
import logging
import os
import platform
import re
import shutil
import subprocess
from typing import Callable, Optional

from .shell_info import detect_runtime

__all__ = [
    "detect_cpu",
    "detect_gpu",
    "detect_memory_total",
    "detect_disk",
    "detect_screen",
    "clear_cache",
]

_logger = logging.getLogger(__name__)

#: 无法检测时的展示文本（与「GUI 程序」行的 ``unknown`` 约定一致）
UNKNOWN = "unknown"

#: 子进程探测上限（多数探测命令毫秒级返回，2s 为兜底）
_PROBE_TIMEOUT = 2.0

#: macOS system_profiler 启动较慢，单独放宽上限
_MAC_PROFILER_TIMEOUT = 5.0

#: 进程级缓存：键 → 已格式化的展示文本（空串表示检测失败）
_CACHE: dict = {}
#: macOS ``system_profiler SPDisplaysDataType`` 的解析结果缓存
_MACOS_DISPLAY_CACHE: dict = {}

#: 注册表显示适配器类键（Windows Display 类，含各 GPU 子键 0000/0001...）
_DISPLAY_CLASS_KEY = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"

#: Cygwin 注册表虚拟文件系统根（原生 Windows 上不存在，读失败即忽略）
_PROC_REGISTRY_ROOT = "/proc/registry/HKEY_LOCAL_MACHINE"

#: Linux /sys/class/drm 厂商 ID → 可读标签（lspci / nvidia-smi 都不可用时的兜底）
_GPU_VENDORS = {
    "0x10de": "NVIDIA GPU",
    "0x1002": "AMD GPU",
    "0x8086": "Intel GPU",
}

#: lspci 中属于 GPU 的设备类（``lspci -mm`` 的类字段原文）
_GPU_LSPCI_CLASSES = ("VGA compatible controller", "3D controller", "Display controller")


# ═══════════════════════════════════════════════════════════════
# 进程内缓存
# ═══════════════════════════════════════════════════════════════


def clear_cache() -> None:
    """清空检测结果缓存（测试隔离用；下次调用会重新探测）。"""
    _CACHE.clear()
    _MACOS_DISPLAY_CACHE.clear()


def _cached(key: str, producer: Callable[[], str]) -> str:
    """按 ``key`` 缓存探测结果；探测抛异常时记 debug 日志并按空串缓存。"""
    if key in _CACHE:
        return _CACHE[key]
    value = ""
    try:
        value = str(producer() or "").strip()
    except Exception:
        _logger.debug("硬件信息检测失败: %s", key, exc_info=True)
        value = ""
    _CACHE[key] = value
    return value


# ═══════════════════════════════════════════════════════════════
# 平台 / 子进程 / 注册表 / 格式化基础工具
# ═══════════════════════════════════════════════════════════════


def _platform_kind() -> str:
    """归并平台族：``windows`` / ``macos`` / ``linux`` / ``unknown``。

    Cygwin / MSYS2 归入 ``windows``（可读 Windows 注册表、调 user32），
    WSL / Termux 归入 ``linux``。
    """
    try:
        runtime = detect_runtime()
    except Exception:
        runtime = ""
    if runtime in ("Windows", "Cygwin", "MSYS2"):
        return "windows"
    if runtime == "macOS":
        return "macos"
    if runtime in ("Linux", "WSL", "Termux") or runtime.endswith("BSD"):
        return "linux"
    raw = (platform.system() or "").lower()
    if "windows" in raw or os.name == "nt":
        return "windows"
    if "darwin" in raw:
        return "macos"
    if "linux" in raw or "bsd" in raw or raw == "android":
        return "linux"
    return "unknown"


def _run_text(argv: list, timeout: float = _PROBE_TIMEOUT) -> str:
    """执行探测命令并返回 stdout 文本（失败 / 超时 / 非零退出返回空串）。"""
    try:
        completed = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if completed.returncode != 0:
        return ""
    return (completed.stdout or b"").decode("utf-8", "replace")


def _win_dll(name: str):
    """加载 Win32 DLL：原生 Windows 走 ``ctypes.windll``，Cygwin 走 ``cdll.LoadLibrary``。"""
    try:
        windll = getattr(ctypes, "windll", None)
        if windll is not None:
            return getattr(windll, name)
        return ctypes.cdll.LoadLibrary(f"{name}.dll")
    except Exception:
        return None


def _winreg_query(subkey: str, value_name: str) -> str:
    """原生 Windows：读 HKLM\\<subkey> 下的字符串值（失败返回空串）。"""
    try:
        import winreg
    except ImportError:
        return ""
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subkey) as key:
            value, _value_type = winreg.QueryValueEx(key, value_name)
    except OSError:
        return ""
    if not isinstance(value, str):
        return ""
    return value.replace("\x00", "").strip()


def _winreg_subkeys(subkey: str) -> list:
    """原生 Windows：枚举 HKLM\\<subkey> 下的数字子键名（0000/0001...）。"""
    try:
        import winreg
    except ImportError:
        return []
    names: list = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subkey) as key:
            index = 0
            while True:
                try:
                    name = winreg.EnumKey(key, index)
                except OSError:
                    break
                index += 1
                if re.fullmatch(r"\d+", name):
                    names.append(name)
    except OSError:
        return []
    return sorted(names)


def _proc_registry_read(subkey: str, value_name: str) -> str:
    """Cygwin：经 ``/proc/registry`` 虚拟文件系统读 HKLM\\<subkey> 下的值。"""
    path = os.path.join(_PROC_REGISTRY_ROOT, subkey.replace("\\", "/"), value_name)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().replace("\x00", "").strip()
    except OSError:
        return ""


def _proc_registry_subkeys(subkey: str) -> list:
    """Cygwin：枚举 ``/proc/registry`` 下 HKLM\\<subkey> 的数字子键。"""
    try:
        names = os.listdir(os.path.join(_PROC_REGISTRY_ROOT, subkey.replace("\\", "/")))
    except OSError:
        return []
    return sorted(name for name in names if re.fullmatch(r"\d+", name))


def _registry_query(subkey: str, value_name: str) -> str:
    """读 HKLM\\<subkey> 的字符串值：winreg 优先，Cygwin 回退 ``/proc/registry``。"""
    value = ""
    try:
        value = _winreg_query(subkey, value_name)
    except Exception:
        value = ""
    if value:
        return value
    return _proc_registry_read(subkey, value_name)


def _registry_subkeys(subkey: str) -> list:
    """枚举 HKLM\\<subkey> 的数字子键：winreg 优先，Cygwin 回退 ``/proc/registry``。"""
    names: list = []
    try:
        names = _winreg_subkeys(subkey)
    except Exception:
        names = []
    if names:
        return names
    return _proc_registry_subkeys(subkey)


def _normalize_name(text: str) -> str:
    """折叠空白（CPU / GPU 型号在注册表里常带多个连续空格）。"""
    return re.sub(r"\s+", " ", (text or "").strip())


def _int_or_none(value) -> Optional[int]:
    """把探测文本转成正整数（非法 / 非正返回 None）。"""
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _format_bytes(num: float) -> str:
    """字节数 → 人类可读文本（1024 进制，最多 1 位小数，去掉多余的 ``.0``）。"""
    if not num or num <= 0:
        return ""
    value = float(num)
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    index = 0
    while value >= 1024 and index < len(units) - 1:
        value /= 1024.0
        index += 1
    if index == 0:
        return f"{int(value)} B"
    text = f"{value:.1f}".rstrip("0").rstrip(".")
    return f"{text} {units[index]}"


# ═══════════════════════════════════════════════════════════════
# CPU
# ═══════════════════════════════════════════════════════════════


def _parse_cpuinfo(text: str) -> tuple:
    """解析 /proc/cpuinfo 文本 → ``(型号, 物理核数, 逻辑核数)``。

    物理核优先按 ``(physical id, core id)`` 去重（Cygwin 的 ``cpu cores``
    字段不可靠，实测给的是逻辑核数）；没有 core id 时退到 ``cpu cores`` ×
    物理包数。缺省项返回 ``None``。
    """
    records: list = []
    current: dict = {}
    for line in text.splitlines():
        if not line.strip():
            if current:
                records.append(current)
                current = {}
            continue
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if key == "processor" and current:
            records.append(current)
            current = {}
        current[key] = value
    if current:
        records.append(current)

    model = ""
    for field in ("model name", "cpu model", "Hardware", "Processor"):
        for record in records:
            candidate = (record.get(field) or "").strip()
            if candidate and candidate.lower() != "processor":
                model = candidate
                break
        if model:
            break

    logical = sum(1 for record in records if "processor" in record) or None

    cores = set()
    for record in records:
        if "core id" in record:
            cores.add((record.get("physical id", "0"), record["core id"]))
    physical = len(cores) or None
    if physical is None:
        raw_cores = ""
        for record in records:
            raw_cores = (record.get("cpu cores") or "").strip()
            if raw_cores:
                break
        if raw_cores.isdigit():
            packages = {record.get("physical id", "0") for record in records} or {"0"}
            physical = int(raw_cores) * len(packages)

    return (model, physical, logical)


def _cpu_from_proc_cpuinfo() -> tuple:
    """读 /proc/cpuinfo → ``(型号, 物理核数, 逻辑核数)``（不可读返回空三元组）。"""
    try:
        with open("/proc/cpuinfo", "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return ("", None, None)
    return _parse_cpuinfo(text)


def _sysctl_value(name: str) -> str:
    """macOS ``sysctl -n <name>``（sysctl 不可用返回空串）。"""
    exe = shutil.which("sysctl")
    if not exe:
        return ""
    return _run_text([exe, "-n", name]).strip()


def _psutil_physical_cores() -> Optional[int]:
    """psutil（若已安装）的物理核数；不可用返回 None。"""
    try:
        import psutil

        count = psutil.cpu_count(logical=False)
    except Exception:
        return None
    return int(count) if count else None


def _cpu_text() -> str:
    """CPU 展示文本：``<型号> (<物理核> 核 <逻辑核> 线程)``。"""
    kind = _platform_kind()
    name = ""
    physical: Optional[int] = None
    logical: Optional[int] = None

    if kind == "linux":
        name, physical, logical = _cpu_from_proc_cpuinfo()
    elif kind == "macos":
        name = _sysctl_value("machdep.cpu.brand_string") or _sysctl_value("hw.model")
        physical = _int_or_none(_sysctl_value("hw.physicalcpu"))
        logical = _int_or_none(_sysctl_value("hw.logicalcpu"))
    elif kind == "windows":
        # Cygwin 有 /proc/cpuinfo（含物理核 / 逻辑核），优先于注册表；
        # 原生 Windows 无 /proc/cpuinfo，回退注册表 ProcessorNameString。
        name, physical, logical = _cpu_from_proc_cpuinfo()
        if not name:
            name = (
                _registry_query(r"HARDWARE\DESCRIPTION\System\CentralProcessor\0", "ProcessorNameString")
                or _registry_query(r"HARDWARE\DESCRIPTION\System\CentralProcessor\1", "ProcessorNameString")
            )
        if physical is None:
            physical = _psutil_physical_cores()
        if not name:
            name = platform.processor() or ""

    if not name:
        name = platform.processor() or ""
    if not logical:
        logical = os.cpu_count()

    name = _normalize_name(name)
    detail = ""
    if physical:
        detail = f"{physical} 核 {logical or physical} 线程"
    elif logical:
        detail = f"{logical} 逻辑核"

    if name and detail:
        return f"{name} ({detail})"
    return name or detail


# ═══════════════════════════════════════════════════════════════
# GPU
# ═══════════════════════════════════════════════════════════════


def _parse_lspci_mm(text: str) -> list:
    """解析 ``lspci -mm`` 输出 → GPU 型号列表（VGA / 3D / Display 控制器）。"""
    gpus: list = []
    for line in text.splitlines():
        quoted = re.findall(r'"([^"]*)"', line)
        if len(quoted) < 3:
            continue
        class_index = -1
        for index, value in enumerate(quoted):
            if value in _GPU_LSPCI_CLASSES:
                class_index = index
                break
        if class_index < 0 or len(quoted) <= class_index + 2:
            continue
        vendor = quoted[class_index + 1].strip()
        device = quoted[class_index + 2].strip()
        name = f"{vendor} {device}".strip()
        if name and name not in gpus:
            gpus.append(name)
    return gpus


def _parse_system_profiler(text: str) -> tuple:
    """解析 ``system_profiler SPDisplaysDataType`` → ``(GPU 列表, 分辨率文本)``。"""
    gpus: list = []
    screen = ""
    for line in text.splitlines():
        match = re.match(r"^\s*(?:Chipset Model|Chip):\s*(.+?)\s*$", line)
        if match:
            name = match.group(1).strip()
            if name and name not in gpus:
                gpus.append(name)
            continue
        if not screen:
            match = re.match(r"^\s*Resolution:\s*(\d+)\s*x\s*(\d+)", line)
            if match:
                screen = f"{match.group(1)}x{match.group(2)}"
    return (gpus, screen)


def _macos_display_info() -> tuple:
    """macOS 显示信息缓存：``(GPU 列表, 分辨率文本)``。"""
    if "value" in _MACOS_DISPLAY_CACHE:
        return _MACOS_DISPLAY_CACHE["value"]
    gpus: list = []
    screen = ""
    exe = shutil.which("system_profiler")
    if exe:
        text = _run_text([exe, "SPDisplaysDataType"], timeout=_MAC_PROFILER_TIMEOUT)
        gpus, screen = _parse_system_profiler(text)
    result = (gpus, screen)
    _MACOS_DISPLAY_CACHE["value"] = result
    return result


def _windows_gpu_names() -> list:
    """Windows / Cygwin：显示适配器注册表 DriverDesc（回退 nvidia-smi）。"""
    names: list = []
    for subkey in _registry_subkeys(_DISPLAY_CLASS_KEY):
        desc = _registry_query(f"{_DISPLAY_CLASS_KEY}\\{subkey}", "DriverDesc")
        desc = _normalize_name(desc)
        if desc and desc not in names:
            names.append(desc)
    if names:
        return names
    exe = shutil.which("nvidia-smi")
    if exe:
        text = _run_text([exe, "--query-gpu=name", "--format=csv,noheader"])
        names = [line.strip() for line in text.splitlines() if line.strip()]
    return names


def _linux_gpu_vendor_names() -> list:
    """Linux /sys/class/drm 厂商兜底（lspci / nvidia-smi 都不可用时）。"""
    names: list = []
    try:
        entries = sorted(os.listdir("/sys/class/drm"))
    except OSError:
        return []
    for entry in entries:
        if not re.fullmatch(r"card\d+", entry):
            continue
        vendor_path = os.path.join("/sys/class/drm", entry, "device", "vendor")
        try:
            with open(vendor_path, "r", encoding="utf-8", errors="replace") as fh:
                vendor = fh.read().strip().lower()
        except OSError:
            continue
        label = _GPU_VENDORS.get(vendor)
        if label and label not in names:
            names.append(label)
    return names


def _linux_gpu_names() -> list:
    """Linux：lspci -mm → nvidia-smi → /sys/class/drm 厂商兜底。"""
    exe = shutil.which("lspci")
    if exe:
        names = _parse_lspci_mm(_run_text([exe, "-mm"]))
        if names:
            return names
    exe = shutil.which("nvidia-smi")
    if exe:
        text = _run_text([exe, "--query-gpu=name", "--format=csv,noheader"])
        names = [line.strip() for line in text.splitlines() if line.strip()]
        if names:
            return names
    return _linux_gpu_vendor_names()


def _gpu_text() -> str:
    """GPU 展示文本（多块 GPU 用 ``; `` 连接）。"""
    kind = _platform_kind()
    names: list = []
    if kind == "windows":
        names = _windows_gpu_names()
    elif kind == "macos":
        names = _macos_display_info()[0]
    elif kind == "linux":
        names = _linux_gpu_names()
    return "; ".join(_normalize_name(name) for name in names if name)


# ═══════════════════════════════════════════════════════════════
# 内存
# ═══════════════════════════════════════════════════════════════


def _parse_meminfo_total(text: str) -> int:
    """解析 /proc/meminfo 文本的 ``MemTotal`` → 字节数（缺失 / 非法返回 0）。"""
    for line in text.splitlines():
        if line.startswith("MemTotal:"):
            parts = line.split()
            if len(parts) >= 2:
                try:
                    return int(parts[1]) * 1024
                except ValueError:
                    return 0
    return 0


def _proc_meminfo_total_bytes() -> int:
    """读 /proc/meminfo 的 MemTotal（不可读返回 0）。"""
    try:
        with open("/proc/meminfo", "r", encoding="utf-8", errors="replace") as fh:
            return _parse_meminfo_total(fh.read())
    except OSError:
        return 0


class _MEMORYSTATUSEX(ctypes.Structure):
    """Win32 ``MEMORYSTATUSEX`` 结构（字段用定宽类型，Cygwin 下 ``c_ulong`` 为 8 字节）。"""

    _fields_ = [
        ("dwLength", ctypes.c_uint32),
        ("dwMemoryLoad", ctypes.c_uint32),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


def _win_total_memory_bytes() -> int:
    """Windows / Cygwin：``GlobalMemoryStatusEx`` 取物理内存总量。"""
    kernel32 = _win_dll("kernel32")
    if kernel32 is None:
        return 0
    try:
        status = _MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if not kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return 0
        return int(status.ullTotalPhys)
    except Exception:
        return 0


def _sysconf_total_bytes() -> int:
    """POSIX ``os.sysconf`` 兜底（SC_PHYS_PAGES × SC_PAGE_SIZE）。"""
    try:
        pages = int(os.sysconf("SC_PHYS_PAGES"))
        page_size = int(os.sysconf("SC_PAGE_SIZE"))
    except (AttributeError, ValueError, OSError):
        return 0
    return pages * page_size if pages > 0 and page_size > 0 else 0


def _psutil_total_bytes() -> int:
    """psutil（若已安装）的物理内存总量。"""
    try:
        import psutil

        return int(psutil.virtual_memory().total)
    except Exception:
        return 0


def _memory_total_text() -> str:
    """物理内存总量展示文本（如 ``15.3 GB``）。"""
    kind = _platform_kind()
    total = 0
    if kind == "linux":
        total = _proc_meminfo_total_bytes() or _sysconf_total_bytes() or _psutil_total_bytes()
    elif kind == "windows":
        total = _win_total_memory_bytes() or _proc_meminfo_total_bytes() or _psutil_total_bytes()
    elif kind == "macos":
        total = _int_or_none(_sysctl_value("hw.memsize")) or _psutil_total_bytes()
    else:
        total = _psutil_total_bytes() or _proc_meminfo_total_bytes() or _sysconf_total_bytes()
    return _format_bytes(total)


# ═══════════════════════════════════════════════════════════════
# 硬盘
# ═══════════════════════════════════════════════════════════════


def _disk_root() -> str:
    """磁盘容量统计的挂载点：当前盘根（Unix ``/``，Windows ``C:\\``）。"""
    try:
        return os.path.abspath(os.sep)
    except Exception:
        return os.sep


def _disk_text() -> str:
    """系统盘容量展示文本：``<总量> 总，<可用> 可用``。"""
    try:
        usage = shutil.disk_usage(_disk_root())
    except OSError:
        return ""
    total = _format_bytes(usage.total)
    free = _format_bytes(usage.free)
    if not total:
        return ""
    if not free:
        return f"{total} 总"
    return f"{total} 总，{free} 可用"


# ═══════════════════════════════════════════════════════════════
# 屏幕
# ═══════════════════════════════════════════════════════════════


def _parse_xrandr(text: str) -> str:
    """解析 ``xrandr --current`` 的 ``current W x H`` → ``WxH``（缺失返回空串）。"""
    match = re.search(r"current\s+(\d+)\s*x\s*(\d+)", text)
    if not match:
        return ""
    return f"{match.group(1)}x{match.group(2)}"


def _win_screen_text() -> str:
    """Windows / Cygwin：``GetSystemMetrics`` 取主屏像素（并附显示器数量）。"""
    user32 = _win_dll("user32")
    if user32 is None:
        return ""
    try:
        width = int(user32.GetSystemMetrics(0))
        height = int(user32.GetSystemMetrics(1))
    except Exception:
        return ""
    if width <= 0 or height <= 0:
        return ""
    monitors = 0
    try:
        monitors = int(user32.GetSystemMetrics(80))
    except Exception:
        monitors = 0
    if monitors > 1:
        return f"{width}x{height}（{monitors} 台显示器）"
    return f"{width}x{height}"


def _linux_screen_text() -> str:
    """Linux：xrandr → Wayland wlr-randr → DRM modes 兜底。"""
    env = os.environ
    if env.get("DISPLAY"):
        exe = shutil.which("xrandr")
        if exe:
            screen = _parse_xrandr(_run_text([exe, "--current"]))
            if screen:
                return screen
    if env.get("WAYLAND_DISPLAY"):
        exe = shutil.which("wlr-randr")
        if exe:
            match = re.search(r"(\d+)x(\d+)\s*px", _run_text([exe]))
            if match:
                return f"{match.group(1)}x{match.group(2)}"
    try:
        entries = sorted(os.listdir("/sys/class/drm"))
    except OSError:
        return ""
    for entry in entries:
        if not re.match(r"card\d+-", entry):
            continue
        try:
            with open(f"/sys/class/drm/{entry}/modes", "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if re.fullmatch(r"\d+x\d+", line):
                        return line
        except OSError:
            continue
    return ""


def _screen_text() -> str:
    """屏幕分辨率展示文本（无图形会话返回空串 → ``unknown``）。"""
    kind = _platform_kind()
    if kind == "windows":
        return _win_screen_text()
    if kind == "macos":
        return _macos_display_info()[1]
    if kind == "linux":
        return _linux_screen_text()
    return ""


# ═══════════════════════════════════════════════════════════════
# 对外接口（进程内缓存；检测失败返回 ``unknown``）
# ═══════════════════════════════════════════════════════════════


def detect_cpu() -> str:
    """CPU 型号与核心数（如 ``AMD Ryzen 9 6900HX ... (8 核 16 线程)``）。"""
    return _cached("cpu", _cpu_text) or UNKNOWN


def detect_gpu() -> str:
    """GPU 型号列表（多块用 ``; `` 连接；无 GPU 返回 ``unknown``）。"""
    return _cached("gpu", _gpu_text) or UNKNOWN


def detect_memory_total() -> str:
    """物理内存总量（如 ``15.3 GB``）。"""
    return _cached("memory", _memory_total_text) or UNKNOWN


def detect_disk() -> str:
    """系统盘容量与可用空间（如 ``341 GB 总，110 GB 可用``）。"""
    return _cached("disk", _disk_text) or UNKNOWN


def detect_screen() -> str:
    """屏幕分辨率（如 ``1920x1080``；无图形会话返回 ``unknown``）。"""
    return _cached("screen", _screen_text) or UNKNOWN
