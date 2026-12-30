"""恢复命令绝对路径回归测试。

需求：退出提示「再见   恢复: python chat.py --load <id>」里的 ``chat.py``
须显示为**绝对路径**（与当前工作目录无关，复制到任意目录都能直接执行）。
"""

from __future__ import annotations

from pathlib import Path

from src import chat_msgs, paths


def test_default_recover_cmd_uses_absolute_chat_script_path() -> None:
    script = str(paths.CHAT_SCRIPT_PATH)
    assert Path(script).is_absolute()
    assert script.endswith("chat.py")
    assert chat_msgs.get_recover_cmd("abc123") == f"python {script} --load abc123"


def test_recover_cmd_quotes_script_path_with_spaces(monkeypatch) -> None:
    spaced = Path("/tmp/my project/chat.py")
    monkeypatch.setattr(chat_msgs, "CHAT_SCRIPT_PATH", spaced)
    assert chat_msgs.get_recover_cmd("sid") == f'python "{spaced}" --load sid'


def test_recover_cmd_explicit_script_is_kept() -> None:
    assert chat_msgs.get_recover_cmd("sid", script="other.py") == "python other.py --load sid"


def test_exit_note_uses_absolute_recover_cmd() -> None:
    from src.app_loop import _utils

    notes: list[str] = []

    class _Ui:
        def set_exit_note(self, note: str) -> None:
            notes.append(note)

    class _Session:
        messages = [{"role": "user", "content": "hi"}]

        def save(self) -> str:
            return "sid123"

    _utils._save_and_show_recover(_Session(), _Ui())
    assert len(notes) == 1
    assert f"python {paths.CHAT_SCRIPT_PATH} --load sid123" in notes[0]
