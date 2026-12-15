"""技能文件写入 — 新增 / 编辑 / 改名保存（SKILL.md 目录包与扁平文件）。

与 ``discovery`` / ``frontmatter`` 对称的写入面：把结构化字段渲染为
frontmatter + Markdown 正文，写入项目 ``.skills`` 或已安装技能文件。

约定：
- 受管字段：``name`` / ``description`` / ``whenToUse`` /
  ``disable-model-invocation`` / ``user-invocable``（``discovery`` 解析的
  frontmatter 键）；
- 编辑保存时保留原文件 frontmatter 中其它键（``metadata`` / 未知键），
  不丢用户数据；
- 新增技能写入目录包 ``<root>/<name>/SKILL.md``；
- 改名时同步重命名文件/目录（目录包目录名等于旧技能名时 / 扁平文件名为
  ``<旧名>.md`` 时）；其余情形（如 ``installed/<owner>__<repo>/SKILL.md``
  共享目录中的技能）只改 frontmatter，避免动到同目录其它技能。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional

from .frontmatter import parse_frontmatter
from .models import is_skill_name

__all__ = [
    "SkillStoreError",
    "create_skill",
    "load_skill_extra",
    "render_skill_markdown",
    "update_skill",
    "validate_skill_fields",
]


class SkillStoreError(Exception):
    """技能写入失败（校验 / 路径冲突 / 磁盘操作）。"""


#: frontmatter 受管键（由表单字段生成；其余键编辑时原样保留）。
_MANAGED_KEYS = (
    "name",
    "description",
    "whenToUse",
    "disable-model-invocation",
    "user-invocable",
)

#: 技能名长度上限（kebab-case）。
_SKILL_NAME_MAX = 64
#: 描述长度上限（frontmatter 单行）。
_DESCRIPTION_MAX = 512

#: 需要加引号的 YAML 保留字（不区分大小写）。
_YAML_KEYWORDS = {"true", "false", "yes", "no", "on", "off", "null", "~", "none"}
#: YAML 标量中的特殊字符（含任一即加引号）。
_YAML_SPECIAL = set("#:{}[],&*!|>'\"%@`")
#: 整数/浮点数形态（未加引号会被解析为数字）。
_NUMBER_RE = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$")


def validate_skill_fields(name: str, description: str) -> str:
    """校验技能名与描述 → 错误文本（空串 = 合法）。"""
    clean_name = str(name or "").strip()
    clean_desc = " ".join(str(description or "").split())
    if not clean_name:
        return "技能名不能为空"
    if len(clean_name) > _SKILL_NAME_MAX:
        return f"技能名过长（最多 {_SKILL_NAME_MAX} 个字符）"
    if not is_skill_name(clean_name):
        return "技能名须为小写 kebab-case（如 my-skill）"
    if not clean_desc:
        return "描述不能为空"
    if len(clean_desc) > _DESCRIPTION_MAX:
        return f"描述过长（最多 {_DESCRIPTION_MAX} 个字符）"
    return ""


def _needs_quote(text: str) -> bool:
    if not text or text != text.strip():
        return True
    if text.lower() in _YAML_KEYWORDS:
        return True
    if _NUMBER_RE.match(text):
        return True
    if text.startswith(("- ", "? ", ": ")) or " #" in text:
        return True
    for ch in text:
        if ord(ch) < 32 or ord(ch) == 127 or ch in _YAML_SPECIAL:
            return True
    return False


def _scalar_text(value: Any) -> str:
    """YAML 标量序列化（字符串按需加双引号，布尔/数字/None 直接输出）。"""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    return json.dumps(text, ensure_ascii=False) if _needs_quote(text) else text


def _key_text(key: str) -> str:
    return _scalar_text(str(key))


def _yaml_lines(key: str, value: Any, indent: int) -> list:
    """任意 frontmatter 值 → YAML 行（支持标量 / 列表 / 嵌套字典）。"""
    pad = " " * indent
    if isinstance(value, dict):
        if not value:
            return [f"{pad}{_key_text(key)}: {{}}"]
        lines = [f"{pad}{_key_text(key)}:"]
        for sub_key, sub_value in value.items():
            lines.extend(_yaml_lines(str(sub_key), sub_value, indent + 2))
        return lines
    if isinstance(value, (list, tuple)):
        if not value:
            return [f"{pad}{_key_text(key)}: []"]
        lines = [f"{pad}{_key_text(key)}:"]
        for item in value:
            if isinstance(item, (dict, list, tuple)):
                # 复合元素写成 YAML flow 形式（JSON 是合法 YAML）
                lines.append(
                    f"{pad}  - {json.dumps(item, ensure_ascii=False)}"
                )
            else:
                lines.append(f"{pad}  - {_scalar_text(item)}")
        return lines
    return [f"{pad}{_key_text(key)}: {_scalar_text(value)}"]


def render_skill_markdown(
    *,
    name: str,
    description: str,
    when_to_use: str = "",
    model_invocable: bool = True,
    user_invocable: bool = True,
    content: str = "",
    extra: Optional[Dict[str, Any]] = None,
) -> str:
    """结构化字段 → 技能文件全文（frontmatter + Markdown 正文）。

    ``extra`` 为原文件 frontmatter 中除受管键以外的字段（编辑保存时保留）。
    """
    clean_name = str(name or "").strip()
    clean_desc = " ".join(str(description or "").split())
    clean_when = " ".join(str(when_to_use or "").split())
    lines = [
        "---",
        f"name: {_scalar_text(clean_name)}",
        f"description: {_scalar_text(clean_desc)}",
    ]
    if clean_when:
        lines.append(f"whenToUse: {_scalar_text(clean_when)}")
    # 调用开关只写非默认值：discovery 缺省为模型/用户均可调用
    if not model_invocable:
        lines.append("disable-model-invocation: true")
    if not user_invocable:
        lines.append("user-invocable: false")
    if isinstance(extra, dict):
        for key, value in extra.items():
            if str(key) in _MANAGED_KEYS:
                continue
            lines.extend(_yaml_lines(str(key), value, 0))
    lines.append("---")
    body = str(content or "").replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if body:
        lines.append(body)
    return "\n".join(lines) + "\n"


def load_skill_extra(path: Any) -> Dict[str, Any]:
    """读取技能文件 frontmatter 中除受管键以外的字段（读取失败返回空 dict）。"""
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    parsed = parse_frontmatter(raw)
    if parsed is None:
        return {}
    data, _body = parsed
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if str(k) not in _MANAGED_KEYS}


def _atomic_write(path: Path, text: str) -> None:
    """原子写入文本文件（同目录临时文件 + os.replace，保留已有文件权限位）。"""
    parent = path.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SkillStoreError(f"创建目录失败：{exc}") from exc
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".~{path.name}.", suffix=".tmp", dir=str(parent),
    )
    try:
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fobj:
                fobj.write(text)
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        if path.exists():
            try:
                os.chmod(tmp_path, os.stat(path).st_mode & 0o777)
            except OSError:
                pass
        os.replace(tmp_path, path)
        tmp_path = ""
    except OSError as exc:
        raise SkillStoreError(f"写入失败：{exc}") from exc
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def create_skill(
    root: Any,
    *,
    name: str,
    description: str,
    when_to_use: str = "",
    model_invocable: bool = True,
    user_invocable: bool = True,
    content: str = "",
) -> Path:
    """在 ``root`` 下新增目录包技能 ``<name>/SKILL.md`` → 新文件路径。

    Raises:
        SkillStoreError: 字段非法 / 目标目录或同名扁平文件已存在 / 写盘失败。
    """
    clean_name = str(name or "").strip()
    clean_desc = " ".join(str(description or "").split())
    err = validate_skill_fields(clean_name, clean_desc)
    if err:
        raise SkillStoreError(err)
    root_path = Path(root)
    target_dir = root_path / clean_name
    target_file = target_dir / "SKILL.md"
    if target_dir.exists() or (root_path / f"{clean_name}.md").exists():
        raise SkillStoreError(f"技能已存在：{clean_name}")
    text = render_skill_markdown(
        name=clean_name,
        description=clean_desc,
        when_to_use=when_to_use,
        model_invocable=model_invocable,
        user_invocable=user_invocable,
        content=content,
    )
    created_dir = not target_dir.exists()
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SkillStoreError(f"创建目录失败：{exc}") from exc
    try:
        _atomic_write(target_file, text)
    except SkillStoreError:
        if created_dir:
            try:
                target_dir.rmdir()
            except OSError:
                pass
        raise
    return target_file


def update_skill(
    path: Any,
    *,
    old_name: str = "",
    name: str,
    description: str,
    when_to_use: str = "",
    model_invocable: bool = True,
    user_invocable: bool = True,
    content: str = "",
) -> Path:
    """编辑已有技能文件并写回（改名时同步重命名文件/目录）→ 新文件路径。

    Raises:
        SkillStoreError: 文件不存在 / 字段非法 / 改名目标已存在 / 写盘失败。
    """
    path = Path(path)
    if not path.is_file():
        raise SkillStoreError(f"技能文件不存在：{path}")
    clean_old = str(old_name or "").strip()
    clean_name = str(name or "").strip()
    clean_desc = " ".join(str(description or "").split())
    err = validate_skill_fields(clean_name, clean_desc)
    if err:
        raise SkillStoreError(err)
    extra = load_skill_extra(path)
    renamed = bool(clean_old and clean_name != clean_old)
    target = path
    old_dir: Optional[Path] = None
    if renamed:
        if path.name == "SKILL.md" and path.parent.name == clean_old:
            new_dir = path.parent.with_name(clean_name)
            flat_conflict = path.parent.parent / f"{clean_name}.md"
            if new_dir.exists() or flat_conflict.exists():
                raise SkillStoreError(f"技能已存在：{clean_name}")
            try:
                old_dir = path.parent
                old_dir.rename(new_dir)
            except OSError as exc:
                raise SkillStoreError(f"重命名目录失败：{exc}") from exc
            target = new_dir / path.name
        elif path.name == f"{clean_old}.md":
            new_file = path.with_name(f"{clean_name}.md")
            dir_conflict = path.parent / clean_name
            if new_file.exists() or dir_conflict.exists():
                raise SkillStoreError(f"技能已存在：{clean_name}")
            try:
                path.rename(new_file)
            except OSError as exc:
                raise SkillStoreError(f"重命名文件失败：{exc}") from exc
            target = new_file
    text = render_skill_markdown(
        name=clean_name,
        description=clean_desc,
        when_to_use=when_to_use,
        model_invocable=model_invocable,
        user_invocable=user_invocable,
        content=content,
        extra=extra,
    )
    try:
        _atomic_write(target, text)
    except SkillStoreError:
        # 已改名但写盘失败：尽量恢复旧路径，避免留下半改名状态
        if old_dir is not None:
            try:
                target.parent.rename(old_dir)
            except OSError:
                pass
        elif target != path:
            try:
                target.rename(path)
            except OSError:
                pass
        raise
    return target
