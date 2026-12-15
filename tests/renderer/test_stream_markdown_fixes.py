"""流式 markdown 修复回归：列表块预览空行 / 未闭合 Front Matter / 触发窗口。

1. 列表项内块级容器预览必须补上 ``TokenStreamOptimizer`` 挂起的分段空行
   （与提交/普通预览路径一致，否则预览少一行、提交瞬间跳变）。
2. 未闭合 Front Matter 的流式预览按 ``_flush_front_matter`` 的回退语义显示
   普通 Markdown（不再全程显示「元信息 (YAML)」卡片、提交瞬间塌缩）。
3. 非追加路径的触发位置扫描窗口必须与 ``_plain_active_window`` /
   ``_window_has_core_markup`` 判定窗口同一口径（修复纯文本活动行被误判为
   含行内标记而走慢路径）。
"""

from __future__ import annotations

from src.renderer.ansi import AnsiStreamRenderer


def _plain(lines) -> list[str]:
    return ["".join(r.text for r in line.runs) for line in lines]


def test_list_block_preview_includes_pending_blank_line() -> None:
    renderer = AnsiStreamRenderer(width=40)
    renderer.write("- item\n\n  ```js\n")
    preview = _plain(renderer.take_preview_lines())
    assert preview[:2] == ["", "  ```js [js]"]
    # 空白行复用只读单例：内容未变时预览快照应保持同一对象
    snap1 = renderer.take_preview_lines()
    snap2 = renderer.take_preview_lines()
    assert snap2 is snap1


def test_unclosed_front_matter_previews_as_markdown_fallback() -> None:
    renderer = AnsiStreamRenderer(width=40)
    for ch in "---\n# title\n\nbody text\n":
        renderer.write(ch)
    preview = _plain(renderer.take_preview_lines())
    assert not any("元信息" in line for line in preview), preview
    renderer.close()
    final = _plain(renderer.take_lines())
    assert preview == final


def test_unclosed_front_matter_fallback_handles_multiline_blocks() -> None:
    renderer = AnsiStreamRenderer(width=40)
    for ch in "---\n| 1 | 2 |\n1. one\n```\ncode\n":
        renderer.write(ch)
    preview = _plain(renderer.take_preview_lines())
    renderer.close()
    final = _plain(renderer.take_lines())
    assert preview == final
    assert final[-3:] == ["```", "code", "```"]


def test_closed_front_matter_still_renders_metadata_card() -> None:
    renderer = AnsiStreamRenderer(width=40)
    renderer.write("---\ntitle: x\n")
    # 尚未出现闭合定界符 → 普通 Markdown 回退形态（不是元信息卡片）
    assert not any(
        "元信息" in line for line in _plain(renderer.take_preview_lines())
    )
    renderer.write("---\n")
    assert any("元信息" in line for line in _plain(renderer.take_lines()))


def test_non_append_scan_uses_same_window_as_plain_check() -> None:
    renderer = AnsiStreamRenderer(width=80)
    content = ("x" * 5000) + "\nshort"
    renderer._note_paragraph_triggers(content)
    assert renderer._plain_active_window(content) is True
    assert renderer._window_has_core_markup(content) is False


def test_non_append_scan_detects_markup_inside_window() -> None:
    renderer = AnsiStreamRenderer(width=80)
    content = ("x" * 5000) + "\n**bold**"
    renderer._note_paragraph_triggers(content)
    assert renderer._plain_active_window(content) is False
    assert renderer._window_has_core_markup(content) is True
