"""三查验证脚本（临时）：真实 PTY 中终端宽度改变 → 全部历史消息重刷上屏。

端到端路径（生产装配，不用 pyte 代替渲染器）：真实 PTY 子进程里启动
``InkSession``（``AppModel`` + ``apply_cmd`` + ``build_app_element`` +
真实 ``InkRenderer`` 写 PTY），父进程把 PTY 从 100x24 改为 60x24（并显式发
SIGWINCH；Cygwin pty 不发信号时由渲染帧 0.2s 尺寸轮询兜底），随后检查
「最后一次清屏之后的输出」是否包含**全部**历史消息——即宽度变化确实整篇
重写所有历史行，而不是只重绘可见视口。

运行：``PYTHONPATH=. python verify/check_width_resize_pty.py``（PASS 退出码 0）。
"""

from __future__ import annotations

import fcntl
import os
import pty
import re
import select
import signal
import struct
import subprocess
import sys
import termios
import time

WIDTH0, HEIGHT0 = 100, 24
WIDTH1 = 60
MSG_COUNT = 40
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _msgs():
    return [
        {"role": "user", "content": f"历史消息 {i:02d} 内容 ABCDEFGHIJKLMNOPQRSTUVWXYZ"}
        for i in range(MSG_COUNT)
    ]


def _set_winsize(fd: int, cols: int, rows: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def child_main() -> int:
    from src.tui._config import TuiConfig
    from src.tui._screen import TerminalWidthCache
    from src.tui.app.app import build_app_element
    from src.tui.app.apply import apply_cmd, coalesce_commands
    from src.tui.app.model import AppModel
    from src.tui.ink.command import DisplayMsgsCmd
    from src.tui.ink.session import InkSession

    model = AppModel()
    model.width = WIDTH0
    session = InkSession(
        model=model,
        apply_cmd=apply_cmd,
        build_tree=build_app_element,
        width_cache=TerminalWidthCache.get_default(),
        config=TuiConfig.defaults(),
        command_coalescer=coalesce_commands,
    )
    session.start()
    session.push_cmd(DisplayMsgsCmd(messages=_msgs()))
    # 留出「首帧 + 历史消息上屏 + 父进程 resize + 新帧重写」的时间窗。
    time.sleep(6.0)
    session.stop()
    return 0


def _drain(master: int, chunks: list[bytes], seconds: float) -> None:
    end = time.time() + seconds
    while time.time() < end:
        remain = max(0.0, end - time.time())
        ready, _, _ = select.select([master], [], [], min(remain, 0.1))
        if not ready:
            continue
        try:
            data = os.read(master, 65536)
        except OSError:
            break
        if not data:
            break
        chunks.append(data)


def parent_main() -> int:
    master, slave = pty.openpty()
    _set_winsize(slave, WIDTH0, HEIGHT0)
    env = dict(os.environ)
    env["PYTHONPATH"] = ROOT + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "--child"],
        cwd=ROOT, env=env, stdin=slave, stdout=slave, stderr=slave,
        start_new_session=True,
    )
    os.close(slave)
    chunks: list[bytes] = []
    try:
        _drain(master, chunks, 2.5)  # 首帧 + 历史消息
        _set_winsize(master, WIDTH1, HEIGHT0)
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGWINCH)
        except (ProcessLookupError, OSError):
            pass
        _drain(master, chunks, 4.0)  # resize 后的整篇重写
        proc.wait(timeout=20)
    finally:
        if proc.poll() is None:
            proc.kill()
        try:
            os.close(master)
        except OSError:
            pass

    out = b"".join(chunks).decode("utf-8", "replace")
    # 取最后一次清屏（宽度变化 → reset(full=True) 先 ED2 再整篇重写）之后的输出。
    clear = "\x1b[2J"
    tail = out.rsplit(clear, 1)[-1] if clear in out else out
    missing = [
        i for i in range(MSG_COUNT)
        if not re.search(rf"历史消息 {i:02d}", tail)
    ]
    frames = out.count(clear)
    print(f"PTY 子进程退出码: {proc.returncode}")
    print(f"总输出字节: {len(out)}，清屏次数: {frames}")
    print(f"最后一次清屏后缺失的历史消息: {missing}")
    print(f"最后一次清屏后输出字节: {len(tail)}")
    ok = frames >= 1 and not missing
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--child":
        sys.exit(child_main())
    sys.exit(parent_main())
