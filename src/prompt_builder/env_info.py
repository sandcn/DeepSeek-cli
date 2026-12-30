from __future__ import annotations

import datetime
import logging
import os
import platform
import re

from .hardware_info import (
    detect_cpu,
    detect_disk,
    detect_gpu,
    detect_memory_total,
    detect_screen,
)
from .shell_info import detect_command_line, detect_gui_program


_SUMMARY_CORE_MAX_ITEMS = 4
_SUMMARY_CORE_MAX_LEN = 50
_SUMMARY_TECH_MAX_ITEMS = 3
_SUMMARY_TRUNCATE_LENGTH = 300

#: 文本约定（写死）：项目内的文本文件一律 UTF-8 编码、LF 行尾。不检测宿主
#: 平台 / locale / 现有文件的实际情况——Windows 原生环境的控制台代码页与
#: CRLF 换行不改变该约定；实际写入侧由 ``file_ops._atomic_write_local``
#: 强制 ``encoding='utf-8'`` + ``newline='\n'`` 保证一致。
TEXT_ENCODING = "utf-8"
LINE_ENDING = "LF"


def _summary_int(key: str, default: int) -> int:
    """摘要参数（数据注册表 ``ui_defaults`` 优先，非法时回退兜底快照）。"""
    from ..presentation_data import ui_default

    try:
        return int(ui_default(key, default))
    except (TypeError, ValueError):
        return default

_logger = logging.getLogger(__name__)


def _resolve_cwd(cwd: str | None = None) -> str:
    if cwd is None:
        return os.getcwd()
    return cwd


def build_environment_info(
    cwd: str | None = None,
) -> str:
    today = datetime.date.today()

    lines = [
        "# 当前执行环境",
        f"- 操作系统: {platform.system()} {platform.release()} ({platform.machine()})",
    ]
    # ★ 硬件规格（CPU / GPU / 内存 / 硬盘 / 屏幕）：向模型声明宿主算力与资源
    #   边界——由 hardware_info 跨平台检测（/proc、注册表、sysctl、xrandr /
    #   GetSystemMetrics 等），进程内缓存；检测不到的项输出 unknown。
    lines.append(f"- CPU: {detect_cpu()}")
    lines.append(f"- GPU: {detect_gpu()}")
    lines.append(f"- 内存: {detect_memory_total()}")
    lines.append(f"- 硬盘: {detect_disk()}")
    lines.append(f"- 屏幕: {detect_screen()}")
    lines.append(f"- 主机名: {platform.node()}")
    lines.append(f"- 日期: {today.year}年{today.month:02d}月{today.day:02d}日")
    # ★ 修复（review 方向）：使用参数 cwd（_resolve_cwd 解析）——修复前
    #   硬编码 os.getcwd()，调用方为子代理 prompt 传入的其他工作目录被忽略。
    lines.append(f"- 工作目录: {_resolve_cwd(cwd)}")
    # ★ 「命令行」「GUI 程序」都带版本号：模型据此判断 Shell / 终端的实际
    #   版本能力（bash 4 vs 5、mintty 2.x vs 3.x），避免按旧版本行为给命令。
    lines.append(f"- 命令行: {detect_command_line(with_version=True)}")
    # ★ GUI 宿主单独一行：承载当前命令行的 GUI 程序（Windows Terminal /
    #   VS Code / ConEmu ...）——「命令行」只描述 Shell 类型，避免把终端
    #   程序混进命令行（如 "cmd (Windows Terminal, Windows)" 误导模型）。
    #   没有图形宿主（SSH / 纯控制台）时输出 unknown。
    lines.append(f"- GUI 程序: {detect_gui_program(with_version=True) or 'unknown'}")
    # ★ 文本编码 / 行尾写死：不随宿主平台变化（Windows 也不输出 GBK / CRLF），
    #   与写入工具的实际行为（UTF-8 + LF）保持一致。
    lines.append(f"- 文本编码格式: {TEXT_ENCODING}")
    lines.append(f"- 行尾格式: {LINE_ENDING}")
    lines.append("")

    return "\n".join(lines) + "\n"


def generate_concise_summary(full_summary: str) -> str:
    lines = full_summary.split('\n')
    concise_parts = []

    for line in lines:
        if line.startswith('# '):
            continue
        stripped = line.strip()
        if stripped and not stripped.startswith('-') and not stripped.startswith('#'):
            concise_parts.append(stripped)
            break

    core_features = _extract_section_items(lines, ['核心功能', '核心功能与特点'],
                                           max_items=_summary_int("summary_core_max_items", _SUMMARY_CORE_MAX_ITEMS),
                                           max_len=_summary_int("summary_core_max_len", _SUMMARY_CORE_MAX_LEN))
    if core_features:
        concise_parts.append("核心功能：" + "；".join(core_features))

    tech_items = _extract_section_items(lines, ['技术栈', '编程语言'],
                                        max_items=_summary_int("summary_tech_max_items", _SUMMARY_TECH_MAX_ITEMS))
    if tech_items:
        concise_parts.append("技术栈：" + "，".join(tech_items))

    if len(concise_parts) < 2:
        return full_summary[:_summary_int("summary_truncate_length", _SUMMARY_TRUNCATE_LENGTH)] + "..."

    result = "项目概述：" + "；".join(concise_parts)
    return result[:600] if len(result) > 600 else result


def _extract_section_items(lines: list, section_names: list, max_items: int = 4, max_len: int = 0) -> list:
    items = []
    in_section = False
    for line in lines:
        if any(re.match(r'^#+\s+' + re.escape(name) + r'(\s|$)', line) for name in section_names):
            in_section = True
            continue
        if in_section:
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith('-') or stripped.startswith('*'):
                item = stripped.lstrip('-* ').replace('**', '')
                if max_len and len(item) > max_len:
                    continue
                items.append(item)
                if len(items) >= max_items:
                    break
            elif not stripped.startswith('-') and not stripped.startswith('*'):
                break
    return items


def build_work_md(name="global.md",summary_mode: str = "concise", cwd: str | None = None) -> str:
    # ★ 修复：cwd 省略时回退进程工作目录——此前直接 os.path.join(None, name)
    #   抛 TypeError，被提词片段容错捕获后静默丢掉 global.md / agent.md。
    path = os.path.join(_resolve_cwd(cwd), name)
    try:
        with open(path, 'r', encoding='utf-8') as f:
            mdstr = f.read().strip()
    except FileNotFoundError:
        return ""
    except OSError as e:
        _logger.warning("读取 %s 失败: %s",name, e)
        return ""
    if not mdstr:
        return ""
    if summary_mode == "concise":
        return (
            f"{generate_concise_summary(mdstr)}\n"
        )
    return (
        f"{mdstr}\n"
    )
