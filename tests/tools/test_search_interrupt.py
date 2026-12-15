"""glob / grep 工具的 ESC 中断回归测试。

背景：ESC 中断最终置位全局 ``threading.Event``（``request_interrupt_async``），
bash 工具在 ``_read_loop`` 中轮询 ``is_interrupted()`` 因而可被打断；glob /
grep 此前没有任何中断检查点——按 ESC 后仍会遍历完目录树 / 跑完搜索。

覆盖：
- glob：执行前已中断返回取消文案；``_sync_find_files`` 遍历中检测中断返回
  None（跨目录提前中止）；大目录 executor 路径（线程内）检测中断返回 None；
  正常路径不受影响。
- grep：执行前已中断；纯 Python 引擎文件收集 / 单文件行循环中断（每
  ``_INTERRUPT_CHECK_STRIDE`` 行检查，提前中止不再匹配后续行）；``execute``
  对 ``_search_py() -> None`` 的处理；rg / grep 子进程等待期间中断 → 杀子进程
  并返回取消文案；子进程正常输出路径不受影响；工具任务被外部取消时同样
  终止子进程。
- 真实全局中断信号（request_interrupt_async / reset_interrupt_async）能直接
  中止两个工具。
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from src.tools import glob as glob_mod
from src.tools import grep as grep_mod
from src.tools.glob import GlobFunc
from src.tools.grep import GrepFunc


# ── 夹具辅助 ──────────────────────────────────────────


def _make_glob_tree(root: Path) -> None:
    (root / "a").mkdir()
    (root / "a" / "x.py").write_text("", encoding="utf-8")
    (root / "b").mkdir()
    (root / "b" / "y.py").write_text("", encoding="utf-8")


def _make_grep_tree(root: Path) -> None:
    (root / "a.py").write_text("needle here\n", encoding="utf-8")


class _FakeProc:
    """搜索子进程桩：``kill()`` 后 ``communicate()`` 收尾（模拟进程被杀）。"""

    def __init__(self, stdout: bytes = b"", stderr: bytes = b"",
                 returncode: int = 0, release_now: bool = False):
        self._stdout = stdout
        self._stderr = stderr
        self._final_rc = returncode
        self.returncode = None
        self.killed = False
        self._released = asyncio.Event()
        if release_now:
            self._released.set()

    async def communicate(self) -> tuple[bytes, bytes]:
        await self._released.wait()
        self.returncode = -9 if self.killed else self._final_rc
        return self._stdout, self._stderr

    def kill(self) -> None:
        self.killed = True
        self._released.set()


# ── glob 中断 ─────────────────────────────────────────


async def test_glob_execute_cancelled_when_interrupted_before_start(
    monkeypatch, tmp_path: Path,
) -> None:
    _make_glob_tree(tmp_path)
    monkeypatch.setattr(glob_mod, "is_interrupted", lambda: True)

    out = await GlobFunc("**/*.py", path=str(tmp_path)).execute()

    assert out == glob_mod._CANCELLED_MSG


def test_glob_sync_traversal_stops_when_interrupted(
    monkeypatch, tmp_path: Path,
) -> None:
    """遍历中（os.walk 首层产出后）置位中断 → 返回 None（提前中止）。"""
    _make_glob_tree(tmp_path)
    flag = {"value": False}
    monkeypatch.setattr(glob_mod, "is_interrupted", lambda: flag["value"])
    real_walk = os.walk

    def walk_then_interrupt(root, topdown=True):
        for item in real_walk(root, topdown=topdown):
            flag["value"] = True
            yield item

    monkeypatch.setattr(glob_mod.os, "walk", walk_then_interrupt)
    tool = GlobFunc("**/*", path=str(tmp_path))

    assert tool._sync_find_files(tmp_path.resolve()) is None


async def test_glob_executor_path_cancelled(monkeypatch, tmp_path: Path) -> None:
    """大目录走 executor：入口未中断、线程内检测到中断 → 返回 None。"""
    _make_glob_tree(tmp_path)
    # 强制走 executor 路径（一级条目阈值降为 0）
    monkeypatch.setattr(glob_mod, "SMALL_DIR_ENTRY_LIMIT", 0)
    calls = {"n": 0}

    def interrupted() -> bool:
        calls["n"] += 1
        return calls["n"] > 1  # 第 1 次为 `_find_files_async` 入口检查

    monkeypatch.setattr(glob_mod, "is_interrupted", interrupted)
    tool = GlobFunc("**/*.py", path=str(tmp_path))

    assert await tool._find_files_async(tmp_path.resolve()) is None


# ── grep 中断（纯 Python 引擎） ────────────────────────


async def test_grep_execute_cancelled_when_interrupted_before_start(
    monkeypatch, tmp_path: Path,
) -> None:
    _make_grep_tree(tmp_path)
    monkeypatch.setattr(grep_mod, "is_interrupted", lambda: True)

    out = await GrepFunc("needle", path=str(tmp_path)).execute()

    assert out == grep_mod._CANCELLED_MSG


def test_grep_collect_files_cancelled_when_interrupted(
    monkeypatch, tmp_path: Path,
) -> None:
    _make_grep_tree(tmp_path)
    monkeypatch.setattr(grep_mod, "is_interrupted", lambda: True)

    assert GrepFunc("needle", path=str(tmp_path))._collect_files() is None


def test_grep_search_file_py_stops_at_line_stride(
    monkeypatch, tmp_path: Path,
) -> None:
    """行循环每 ``_INTERRUPT_CHECK_STRIDE`` 行检查中断并提前返回 True。"""
    big = tmp_path / "big.py"
    big.write_text("needle\n" * (grep_mod._INTERRUPT_CHECK_STRIDE * 2),
                   encoding="utf-8")
    monkeypatch.setattr(grep_mod, "is_interrupted", lambda: True)

    tool = GrepFunc("needle", path=str(tmp_path))
    results: list[tuple[str, int, str]] = []
    interrupted = tool._search_file_py(str(big), results)

    assert interrupted is True
    # 第 stride 行的检查点即中止：只记录前 stride-1 行
    assert len(results) == grep_mod._INTERRUPT_CHECK_STRIDE - 1


def test_grep_search_py_cancelled_when_interrupted(
    monkeypatch, tmp_path: Path,
) -> None:
    _make_grep_tree(tmp_path)
    monkeypatch.setattr(grep_mod, "is_interrupted", lambda: True)

    assert GrepFunc("needle", path=str(tmp_path))._search_py() is None


async def test_grep_execute_handles_pure_python_interrupt(
    monkeypatch, tmp_path: Path,
) -> None:
    """``execute`` 取纯 Python 引擎结果 None → 返回取消文案。"""
    _make_grep_tree(tmp_path)
    monkeypatch.setattr(grep_mod, "is_interrupted", lambda: False)
    tool = GrepFunc("needle", path=str(tmp_path))
    tool._has_rg = False
    tool._has_grep = False
    monkeypatch.setattr(tool, "_search_py", lambda: None)

    assert await tool.execute() == grep_mod._CANCELLED_MSG


# ── grep 中断（rg / grep 子进程引擎） ──────────────────


async def test_communicate_with_interrupt_kills_process(monkeypatch) -> None:
    monkeypatch.setattr(grep_mod, "is_interrupted", lambda: True)
    proc = _FakeProc()

    result = await grep_mod._communicate_with_interrupt(proc)

    assert result is None
    assert proc.killed is True


async def test_communicate_with_interrupt_returns_output(monkeypatch) -> None:
    monkeypatch.setattr(grep_mod, "is_interrupted", lambda: False)
    proc = _FakeProc(stdout=b"out", stderr=b"err", returncode=0, release_now=True)

    assert await grep_mod._communicate_with_interrupt(proc) == (b"out", b"err")


async def test_communicate_with_interrupt_cancelled_kills_process(
    monkeypatch,
) -> None:
    """工具任务被外部取消时同样终止子进程（不留孤儿进程）。"""
    monkeypatch.setattr(grep_mod, "is_interrupted", lambda: False)
    proc = _FakeProc()
    task = asyncio.ensure_future(grep_mod._communicate_with_interrupt(proc))
    await asyncio.sleep(0)  # 让读取任务启动并进入轮询

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert proc.killed is True


@pytest.mark.parametrize("engine", ["rg", "grep"])
async def test_search_subprocess_cancelled_on_interrupt(
    monkeypatch, tmp_path: Path, engine: str,
) -> None:
    _make_grep_tree(tmp_path)
    monkeypatch.setattr(grep_mod, "is_interrupted", lambda: True)
    proc = _FakeProc()

    async def fake_exec(*args, **kwargs):
        return proc

    monkeypatch.setattr(grep_mod.asyncio, "create_subprocess_exec", fake_exec)
    tool = GrepFunc("needle", path=str(tmp_path))

    if engine == "rg":
        out = await tool._search_with_rg()
    else:
        out = await tool._search_with_grep()

    assert out == grep_mod._CANCELLED_MSG
    assert proc.killed is True


async def test_search_with_rg_normal_output(monkeypatch, tmp_path: Path) -> None:
    _make_grep_tree(tmp_path)
    monkeypatch.setattr(grep_mod, "is_interrupted", lambda: False)
    line = f"{tmp_path / 'a.py'}:1:needle here\n".encode("utf-8")
    proc = _FakeProc(stdout=line, returncode=0, release_now=True)

    async def fake_exec(*args, **kwargs):
        return proc

    monkeypatch.setattr(grep_mod.asyncio, "create_subprocess_exec", fake_exec)
    tool = GrepFunc("needle", path=str(tmp_path))

    out = await tool._search_with_rg()

    assert "needle here" in out
    assert grep_mod._CANCELLED_MSG not in out


# ── 真实全局中断信号（ESC 回调最终置位的同一个 Event） ──


async def test_real_global_interrupt_aborts_both_tools(tmp_path: Path) -> None:
    from src.core.interrupt_state import (
        request_interrupt_async,
        reset_interrupt_async,
    )

    _make_glob_tree(tmp_path)
    _make_grep_tree(tmp_path)
    request_interrupt_async()
    try:
        assert await GlobFunc("**/*", path=str(tmp_path)).execute() == (
            glob_mod._CANCELLED_MSG
        )
        assert await GrepFunc("needle", path=str(tmp_path)).execute() == (
            grep_mod._CANCELLED_MSG
        )
    finally:
        reset_interrupt_async()
