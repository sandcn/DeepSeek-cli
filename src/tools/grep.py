"""
grep — 代码搜索工具（三路引擎）

搜索策略（优先顺序）：
  1. ripgrep (rg) — 最快，有则优先
  2. grep — 次选，系统自带
  3. 纯 Python — 零外部依赖兜底

支持：
- 正则搜索
- 按文件类型/路径过滤
- 自动排除非源码目录
- 结构化返回结果（文件:行号:内容）
- 结果超过 1000 行时自动截断（保留前 500 行与后 500 行）
"""

from __future__ import annotations

import asyncio
import fnmatch
import logging
import os
import re

from ._constants import (
    grep_exclude_dirs,
    grep_exclude_files,
    rg_exclude_globs,
    should_exclude_dir,
)
from .base import Func
from ..core.interrupt_state import is_interrupted

logger = logging.getLogger(__name__)

# ── 魔法数字常量 ──────────────────────────────────────
_BLOCK_SIZE = 1024                   # 块大小（字节）
BINARY_CHECK_SIZE = 512              # 二进制检测读取字节数
SMALL_FILE_LIMIT = 512 * _BLOCK_SIZE        # 小文件阈值（512KB）
LARGE_FILE_LIMIT = 10 * _BLOCK_SIZE * _BLOCK_SIZE  # 大文件阈值（10MB）
BUFFER_SIZE = 65536                  # 文件读取缓冲区大小

# ── ESC 中断 ──────────────────────────────────────────
#: 等待子进程输出期间的中断轮询间隔（秒）。与流式层
#: ``src/api/stream/pipeline_async.py`` 的 ``_INTERRUPT_POLL_INTERVAL`` 一致：
#: ESC 响应延迟 ≤ 本间隔。
_INTERRUPT_POLL_INTERVAL = 0.1
#: 纯 Python 引擎逐行搜索时每 N 行检查一次中断标志（平衡响应速度与热路径开销）。
_INTERRUPT_CHECK_STRIDE = 1024
#: 终止搜索子进程后等待其退出 / 收尾的上限（秒）；超时取消读取任务防挂死。
_PROCESS_TERMINATE_WAIT = 5.0
#: ESC 中断时返回给大模型的取消文案（与 bash 工具「(命令已被中断)」语义一致）。
_CANCELLED_MSG = "(搜索已被取消)"

# ── 命令行工具检测 ────────────────────────────────────

_COMMAND_CACHE: dict[str, bool] = {}

async def _check_command_available(cmd: str) -> bool:
    """检测系统是否安装命令行工具（结果缓存，避免重复探测）"""
    if cmd in _COMMAND_CACHE:
        return _COMMAND_CACHE[cmd]
    try:
        proc = await asyncio.create_subprocess_exec(
            cmd, "--version",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        rc = await proc.wait()
        _COMMAND_CACHE[cmd] = rc == 0
    except FileNotFoundError:
        _COMMAND_CACHE[cmd] = False
    return _COMMAND_CACHE[cmd]

async def _check_rg() -> bool:
    """检测系统是否安装 ripgrep"""
    return await _check_command_available("rg")

async def _check_grep() -> bool:
    """检测系统是否安装 grep"""
    return await _check_command_available("grep")


# ── 可中断的子进程等待（rg / grep 引擎共用） ────────────

async def _terminate_search_process(proc, communicate_task: asyncio.Future) -> None:
    """终止搜索子进程并回收其输出读取任务（ESC 中断 / 任务取消时使用）。

    先 ``kill()`` 子进程，再有界等待 ``communicate_task`` 收尾（读到 EOF 并
    收尸）；超时则取消读取任务，避免损坏的管道挂住调用方。清理阶段自身被
    取消（外层再次 cancel）时，取消读取任务后继续向上传播。
    """
    try:
        if proc.returncode is None:
            proc.kill()
    except (ProcessLookupError, OSError):
        pass
    if communicate_task.done():
        return
    try:
        await asyncio.wait_for(
            asyncio.shield(communicate_task), timeout=_PROCESS_TERMINATE_WAIT,
        )
    except asyncio.TimeoutError:
        communicate_task.cancel()
        await asyncio.gather(communicate_task, return_exceptions=True)
    except asyncio.CancelledError:
        communicate_task.cancel()
        await asyncio.gather(communicate_task, return_exceptions=True)
        raise
    except Exception:
        # 读取任务自身的异常（如管道已关闭）：已不再需要其输出，忽略
        pass


async def _communicate_with_interrupt(proc) -> tuple[bytes, bytes] | None:
    """等待搜索子进程输出，期间轮询 ESC 中断标志。

    - 正常完成：返回 ``proc.communicate()`` 的 ``(stdout, stderr)``；
    - ESC 中断（全局中断标志置位）：终止子进程并返回 ``None``（调用方返回
      取消文案）——响应延迟 ≤ :data:`_INTERRUPT_POLL_INTERVAL`；
    - 外部取消（工具任务被 cancel）：同样终止子进程后向上传播
      ``CancelledError``（避免 rg/grep 子进程成为孤儿）。
    """
    communicate_task = asyncio.ensure_future(proc.communicate())
    try:
        while not communicate_task.done():
            if is_interrupted():
                await _terminate_search_process(proc, communicate_task)
                return None
            await asyncio.wait(
                {communicate_task}, timeout=_INTERRUPT_POLL_INTERVAL,
            )
        return communicate_task.result()
    except asyncio.CancelledError:
        try:
            await _terminate_search_process(proc, communicate_task)
        except asyncio.CancelledError:
            pass
        raise

# ── 纯 Python 辅助 ────────────────────────────────────

def _is_binary(data: bytes) -> bool:
    """检测前 512 字节是否包含 null 字节来判断是否为二进制文件"""
    return b"\0" in data[:8192]

# ── 预编译的排除文件 regex（来自生效的 grep 文件排除模式），按模式集缓存 ——
# 消除 _matches_any 中每次 fnmatch 内部的 translate+compile 开销；
# 「一切皆插件」：模式经 _constants 访问器实时查询（可被清单条目覆盖/禁用）。
_GREP_EXCLUDE_RES_CACHE: dict = {}


def _grep_exclude_res() -> list:
    patterns = tuple(grep_exclude_files())
    if _GREP_EXCLUDE_RES_CACHE.get("key") != patterns:
        _GREP_EXCLUDE_RES_CACHE["key"] = patterns
        _GREP_EXCLUDE_RES_CACHE["res"] = [
            re.compile(fnmatch.translate(p)) for p in patterns
        ]
    return _GREP_EXCLUDE_RES_CACHE["res"]


def _matches_any(text: str) -> bool:
    """text 是否匹配生效的 grep 文件排除模式中的任意一个（使用预编译 regex）"""
    for compiled_re in _grep_exclude_res():
        if compiled_re.match(text):
            return True
    return False

# ── 工具类 ────────────────────────────────────────────

class GrepFunc(Func):
    """代码搜索工具 — 在项目源码中搜索正则模式"""

    name = "grep"

    @classmethod
    def to_tool_schema(cls):
        return {
            "type": "function",
            "function": {
                "name": "grep",
                "description": (
                    "按正则搜索内容，返回「文件:行号:内容」列表；优先用 rg/grep，"
                    "缺失时纯 Python 兜底。搜代码一律用它，"
                    "不得用 bash grep 替代（✗ bash grep -rn def src ↦ ✓ grep）。"
                    "自动跳过 .git/node_modules 等目录与二进制文件；"
                    "query 过度复杂时降级为字面量搜索；"
                    "结果超过 1000 行时保留前 500 + 后 500 行。"
                    "例：grep({\"query\": \"def main\\\\(\", \"path\": \"src\", "
                    "\"include\": \"*.py\"})"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "搜索模式（正则，如 def main；过度复杂时降级字面量）",
                        },
                        "path": {
                            "type": "string",
                            "description": "搜索路径（默认当前目录，如 src）",
                        },
                        "include": {
                            "type": "string",
                            "description": "文件类型过滤（空格分隔 glob，如 *.py）",
                        },
                    },
                    "required": ["query"],
                },
            },
        }

    @classmethod
    def display_params(cls, arguments: dict, max_len: int = 80) -> str:
        query = arguments.get("query", "")
        path = arguments.get("path", "")
        include = arguments.get("include", "")
        display = cls._sanitize_display(query)
        extras = []
        if path:
            extras.append(f"in:{path}")
        if include:
            extras.append(f"type:{include}")
        if extras:
            display += f" ({', '.join(extras)})"
        if len(display) > max_len:
            display = display[: max_len - 3] + "..."
        return f"'{display}'"

    def __init__(
        self,
        query: str,
        path: str | None = None,
        include: str | None = None,
    ):
        super().__init__()
        self.query = query
        # 展开 ~（记忆目录位于 ~/.chat/memory/）
        self.path = os.path.expanduser(path) if path else "."
        self.include = include

        # 引擎检测结果缓存（惰性初始化，首次 execute 时填充）
        self._has_rg: bool | None = None
        self._has_grep: bool | None = None

        # 编译正则（纯 Python 兜底用）
        self._pattern: re.Pattern | None = None
        self._regex_error: str | None = None

        # 防止灾难性回溯：检测复杂正则模式，过度复杂时降级为纯字面量搜索
        if (
            self.query.count("+") > 3
            or self.query.count("*") > 3
            or ".*" in self.query
        ):
            search_pattern = re.escape(self.query)
        else:
            search_pattern = self.query
        # ★ 修复（review 方向）：保存统一的搜索模式串供 rg/grep/纯 Python
        #   三引擎共用——修复前 rg/grep 直接传原始 query，灾难性回溯保护
        #   只作用于 Python 兜底引擎，同一查询在不同机器（rg 有无）上
        #   字面量/正则语义不一致。
        self._search_pattern_str = search_pattern

        try:
            self._pattern = re.compile(search_pattern)
        except re.error as e:
            self._pattern = None
            self._regex_error = str(e)

        # 预编译 include 过滤模式
        if self.include:
            self._include_res = [
                re.compile(fnmatch.translate(p.strip()))
                for p in self.include.split()
                if p.strip()
            ]
        else:
            self._include_res = []

    # ── 核心执行（三路引擎选择）─────────────────────────

    async def execute(self) -> str:
        """执行搜索 — 优先 rg → 其次 grep → 纯 Python 兜底。

        ESC 中断（全局中断标志置位）时尽快中止搜索并返回取消文案（与 bash
        工具「(命令已被中断)」语义一致）。
        """
        try:
            if is_interrupted():
                return _CANCELLED_MSG
            # 仅在首次调用时检测引擎（后续复用实例缓存）
            if self._has_rg is None:
                results = await asyncio.gather(_check_rg(), _check_grep(), return_exceptions=True)
                self._has_rg = results[0] if not isinstance(results[0], Exception) else False
                self._has_grep = results[1] if not isinstance(results[1], Exception) else False
                has_rg = self._has_rg
                has_grep = self._has_grep
            else:
                has_rg = self._has_rg
                has_grep = self._has_grep

            # 引擎探测期间可能发生 ESC 中断（gather 不取消探测子进程）→ 再检查
            if is_interrupted():
                return _CANCELLED_MSG

            # 第 1 优先：ripgrep
            if has_rg:
                return await self._search_with_rg()
            # 第 2 优先：grep
            if has_grep:
                return await self._search_with_grep()
            # 兜底：纯 Python
            results = self._search_py()
            if results is None:
                return _CANCELLED_MSG
            return self._format_results(results)
        except asyncio.CancelledError:
            return _CANCELLED_MSG
        except Exception as e:
            logger.exception("搜索异常: %s", self.query[:200])
            return f"(搜索失败: {e})"

    # ═══════════════════════════════════════════════════
    # 引擎 1：ripgrep
    # ═══════════════════════════════════════════════════

    async def _search_with_rg(self) -> str:
        """使用 ripgrep (rg) 搜索"""
        cmd = ["rg", "--line-number", "--no-heading", "--color", "never", "--with-filename"]

        for d in rg_exclude_globs():
            cmd.extend(["--glob", f"!{d}"])

        if self.include:
            for pat in self.include.split():
                pat = pat.strip()
                if pat:
                    cmd.extend(["--glob", pat])

        cmd.append("--regexp")

        cmd.append(self._search_pattern_str)
        cmd.append(self.path)

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        result = await _communicate_with_interrupt(proc)
        if result is None:
            return _CANCELLED_MSG
        stdout, stderr = result

        output = stdout.decode("utf-8", errors="replace")
        err_text = stderr.decode("utf-8", errors="replace").strip()

        if proc.returncode not in (0, 1):
            return f"(rg 搜索失败, code={proc.returncode}: {err_text or '未知错误'})"

        if not output.strip():
            return f"搜索「{self.query}」未找到结果"

        return self._format_lines(output.strip().splitlines())

    # ═══════════════════════════════════════════════════
    # 引擎 2：grep
    # ═══════════════════════════════════════════════════

    async def _search_with_grep(self) -> str:
        """使用 grep 搜索（rg 不可用时的回退方案）

        使用 create_subprocess_exec + 参数列表替代 create_subprocess_shell，
        消除 shell 解析层，从根本上防止命令注入。
        """
        cmd = ["grep", "-r", "-n", "-a", "-H", "-E"]

        for d in grep_exclude_dirs():
            cmd.extend(["--exclude-dir", d])

        exclude_files = grep_exclude_files()
        if exclude_files:
            for d in exclude_files:
                cmd.extend(["--exclude", d])

        if self.include:
            for pat in self.include.split():
                pat = pat.strip()
                if pat:
                    cmd.extend(["--include", pat])

        cmd.append(self._search_pattern_str)
        cmd.append(self.path)

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        result = await _communicate_with_interrupt(proc)
        if result is None:
            return _CANCELLED_MSG
        stdout, stderr = result

        output = stdout.decode("utf-8", errors="replace")
        err_text = stderr.decode("utf-8", errors="replace").strip()

        if proc.returncode not in (0, 1):
            return f"(grep 搜索失败, code={proc.returncode}: {err_text or '未知错误'})"

        if not output.strip():
            return f"搜索「{self.query}」未找到结果"

        return self._format_lines(output.strip().splitlines())

    # ═══════════════════════════════════════════════════
    # 引擎 3：纯 Python（兜底）
    # ═══════════════════════════════════════════════════

    def _should_exclude_by_pattern(self, filename: str) -> bool:
        """判断文件名是否应被排除（如 *.egg-info）"""
        return _matches_any(filename)

    def _matches_include(self, filename: str) -> bool:
        """检查文件名是否匹配 include 过滤条件（使用预编译 regex）"""
        if not self._include_res:
            return True
        for compiled_re in self._include_res:
            if compiled_re.match(filename):
                return True
        return False

    def _collect_files(self) -> list[str] | None:
        """递归收集需要搜索的文件路径列表。

        ESC 中断（全局中断标志置位）时中止收集并返回 ``None``。
        """
        root_path = os.path.abspath(self.path)

        if os.path.isfile(root_path):
            if self._should_exclude_by_pattern(os.path.basename(root_path)):
                return []
            if not self._matches_include(os.path.basename(root_path)):
                return []
            return [root_path]

        if not os.path.isdir(root_path):
            return []

        if is_interrupted():
            return None

        files: list[str] = []
        for dirpath, dirnames, filenames in os.walk(root_path):
            if is_interrupted():
                return None
            for i in range(len(dirnames) - 1, -1, -1):
                if should_exclude_dir(dirnames[i]):
                    del dirnames[i]

            for fname in filenames:
                if is_interrupted():
                    return None
                if self._should_exclude_by_pattern(fname):
                    continue
                if not self._matches_include(fname):
                    continue
                files.append(os.path.join(dirpath, fname))

        files.sort()
        return files

    def _search_py(self) -> list[tuple[str, int, str]] | None:
        """纯 Python 搜索：遍历文件逐行匹配。

        返回: [(filepath, line_number, content), ...]；ESC 中断时返回 ``None``。
        """
        if self._pattern is None:
            return []

        files = self._collect_files()
        if files is None:
            return None
        results: list[tuple[str, int, str]] = []

        for filepath in files:
            if is_interrupted():
                return None
            try:
                if self._search_file_py(filepath, results):
                    return None
            except Exception:
                logger.debug("搜索文件时跳过 %s", filepath, exc_info=True)

        return results

    def _search_file_py(
        self,
        filepath: str,
        results: list[tuple[str, int, str]],
    ) -> bool:
        """在单个文件中搜索匹配行（纯 Python）。

        Returns:
            True 表示搜索被 ESC 中断（调用方应中止整次搜索）；False 正常完成。
        """
        # 二进制检测
        try:
            with open(filepath, "rb") as f:
                head = f.read(BINARY_CHECK_SIZE)
        except OSError:
            return False

        if _is_binary(head):
            return False

        pattern = self._pattern  # 局部变量引用，减少属性查找开销

        # 逐行搜索
        try:
            with open(filepath, "rb", buffering=BUFFER_SIZE) as f:
                f.seek(0, os.SEEK_END)
                fsize = f.tell()
                f.seek(0)

                if fsize < LARGE_FILE_LIMIT:  # < 10MB，一次读入
                    raw = f.read()
                    text = raw.decode("utf-8", errors="replace")
                    for line_num, line in enumerate(text.splitlines(keepends=False), 1):
                        if (line_num % _INTERRUPT_CHECK_STRIDE == 0
                                and is_interrupted()):
                            return True
                        if pattern.search(line):  # 内联 _line_matches，消除函数调用开销
                            results.append((filepath, line_num, line))
                else:
                    # 大文件逐行
                    line_num = 0
                    for raw_line in f:
                        line_num += 1
                        if (line_num % _INTERRUPT_CHECK_STRIDE == 0
                                and is_interrupted()):
                            return True
                        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                        if pattern.search(line):  # 内联 _line_matches，消除函数调用开销
                            results.append((filepath, line_num, line))
        except OSError:
            pass
        return False

    # ── 结果格式化（rg/grep/Python 三路共用）───────────

    @staticmethod
    def _parse_line(line: str) -> tuple[str, int, str] | None:
        """解析单行搜索结果，返回 (filepath, line_number, content) 或 None"""
        match = re.match(r"^(.+?):(\d+):(.*)", line)
        if match:
            return match.group(1), int(match.group(2)), match.group(3)
        return None

    def _format_lines(self, lines: list[str]) -> str:
        """将 rg/grep 原始行格式化为结构化输出"""
        parsed: list[tuple[str, int, str]] = []
        skipped_binary = 0

        for line in lines:
            if not line.strip():
                continue
            if "binary file matches" in line.lower() or "matches (found)" in line.lower():
                skipped_binary += 1
                continue
            result = self._parse_line(line)
            if result:
                parsed.append(result)

        return self._format_results(parsed, skipped_binary)

    # ── 返回给大模型的结果截断（三路引擎共用的 _format_results 出口）──
    MAX_LINES = 1000        # 返回行数硬上限
    HEAD_LINES = 500        # 截断后保留的头部行数
    TAIL_LINES = 500        # 截断后保留的尾部行数

    @classmethod
    def _truncate_output(cls, output: str) -> str:
        """搜索结果超 MAX_LINES 行时截断：保留前 HEAD_LINES 行 + 后 TAIL_LINES 行。

        行数按逻辑行统计（末尾换行产生的空元素不计入，与 bash 工具口径一致）；
        未超上限时原样返回。截断处插入省略标记行（含总行数与省略行数）。
        """
        if not output:
            return output
        lines = output.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        total = len(lines)
        if total <= cls.MAX_LINES:
            return output
        head = lines[: cls.HEAD_LINES]
        tail = lines[-cls.TAIL_LINES:]
        omitted = total - cls.HEAD_LINES - cls.TAIL_LINES
        marker = (
            f"...(结果已截断：共 {total} 行，中间省略 {omitted} 行，"
            f"仅展示前 {cls.HEAD_LINES} 行与后 {cls.TAIL_LINES} 行)"
        )
        return "\n".join(head + [marker] + tail)

    def _format_results(
        self,
        results: list[tuple[str, int, str]],
        skipped_binary: int = 0,
    ) -> str:
        """将匹配结果格式化为结构化输出"""
        total = len(results)

        if total == 0:
            if self._pattern is None:
                return f"(正则表达式错误: {self._regex_error})"
            return f"搜索「{self.query}」未找到结果"

        results.sort(key=lambda x: (x[0], x[1]))

        parts = [f"搜索「{self.query}」共找到 {total} 处匹配:"]

        current_file = None
        for filepath, lineno, content in results:
            if filepath != current_file:
                current_file = filepath
                parts.append("")
                parts.append(f"  {filepath}:")
            display_content = content.strip()
            if len(display_content) > 200:
                display_content = display_content[:200] + "..."
            parts.append(f"    L{lineno}:  {display_content}")

        if skipped_binary:
            parts.append(f"\n  (跳过了 {skipped_binary} 个二进制文件匹配)")

        return self._truncate_output("\n".join(parts))

    # ── 显示 ──

    async def _resolve_engine(self) -> str:
        """解析并缓存搜索引擎名称（"rg" / "grep" / "Python"）。"""
        if self._has_rg is None:
            results = await asyncio.gather(
                _check_rg(), _check_grep(), return_exceptions=True
            )
            self._has_rg = results[0] if not isinstance(results[0], Exception) else False
            self._has_grep = results[1] if not isinstance(results[1], Exception) else False
        return "rg" if self._has_rg else ("grep" if self._has_grep else "Python")

    async def display(self) -> str:
        """终端显示：打印搜索摘要和结果"""
        engine = await self._resolve_engine()
        path_info = f" in:{self.path}" if self.path != "." else ""
        include_info = f" type:{self.include}" if self.include else ""
        return await self._display_result_template(
            header=f"🔍 搜索: {self.query}",
            extra_info=f"引擎: {engine}{path_info}{include_info}",
        )
