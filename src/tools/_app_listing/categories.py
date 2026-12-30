"""已安装应用的类别分类与 ``app_type`` 参数解析（``bash_opt op=list_app``）。

类别标识一律用**英文**（小写下划线）：``browser`` / ``editor`` / ``terminal`` /
``file_manager`` / ``media`` / ``image`` / ``office`` / ``communication`` /
``development`` / ``game`` / ``other``，另加 ``all`` 表示不过滤。

分类来源（优先级从高到低）：

  1. Linux ``.desktop`` 的 ``Categories`` 字段（标准类别，如 ``WebBrowser`` /
     ``TextEditor`` / ``IDE`` / ``TerminalEmulator``）——后端把它放在
     ``InstalledApp.categories`` 里传进来；
  2. 名称 / 可执行文件名 / 启动参数的关键字启发式（跨平台通用：Windows 开始
     菜单快捷方式与注册表 App Paths、macOS ``.app`` 都没有标准类别字段）；
  3. 都不命中 → :data:`CATEGORY_OTHER`（``other``）。

每个应用归入**一个**主类别（关键字按 :data:`_KEYWORD_RULES` 的顺序先命中先得）。
``app_type`` 参数（:func:`parse_app_type`）支持：

  - 省略 / 空 / ``all`` → 不过滤；
  - 单个类别名或英文别名（``browser`` / ``web`` / ``editor`` / ``ide`` /
    ``other`` …；旧的中文写法仍作为输入别名兼容）；
  - 多个类别用逗号 / 分号 / 斜杠分隔（取并集）；
  - 未知类别名 → 返回可读错误（附可用类别清单）。
"""

from __future__ import annotations

from typing import Iterable

CATEGORY_ALL = "all"
CATEGORY_BROWSER = "browser"
CATEGORY_EDITOR = "editor"
CATEGORY_TERMINAL = "terminal"
CATEGORY_FILE_MANAGER = "file_manager"
CATEGORY_MEDIA = "media"
CATEGORY_IMAGE = "image"
CATEGORY_OFFICE = "office"
CATEGORY_COMMUNICATION = "communication"
CATEGORY_DEVELOPMENT = "development"
CATEGORY_GAME = "game"
CATEGORY_OTHER = "other"

#: 全部具体类别（不含 ``all``），顺序即展示顺序
CATEGORIES: tuple[str, ...] = (
    CATEGORY_BROWSER,
    CATEGORY_EDITOR,
    CATEGORY_TERMINAL,
    CATEGORY_FILE_MANAGER,
    CATEGORY_MEDIA,
    CATEGORY_IMAGE,
    CATEGORY_OFFICE,
    CATEGORY_COMMUNICATION,
    CATEGORY_DEVELOPMENT,
    CATEGORY_GAME,
    CATEGORY_OTHER,
)

#: 类别名 → 接受的别名（小写比较；中文别名仅作输入兼容，不对外展示）
_CATEGORY_ALIASES: dict[str, tuple[str, ...]] = {
    CATEGORY_ALL: ("all", "any", "*", "全部", "所有"),
    CATEGORY_BROWSER: ("browser", "web", "webbrowser", "浏览器"),
    CATEGORY_EDITOR: ("editor", "texteditor", "text_editor", "notepad", "编辑器"),
    CATEGORY_TERMINAL: ("terminal", "shell", "console", "cmd", "终端"),
    CATEGORY_FILE_MANAGER: (
        "file_manager", "filemanager", "file manager", "files", "文件管理"),
    CATEGORY_MEDIA: (
        "media", "multimedia", "music", "video", "player", "媒体"),
    CATEGORY_IMAGE: (
        "image", "images", "photo", "photos", "graphics", "图像"),
    CATEGORY_OFFICE: ("office", "document", "办公"),
    CATEGORY_COMMUNICATION: (
        "communication", "chat", "mail", "email", "messaging", "social", "通讯"),
    CATEGORY_DEVELOPMENT: (
        "development", "dev", "programming", "code", "ide", "开发"),
    CATEGORY_GAME: ("game", "games", "游戏"),
    CATEGORY_OTHER: ("other", "misc", "unknown", "其它", "其他"),
}

#: ``.desktop`` Categories 字段 → 类别（按顺序先命中先得；未列出的忽略）
_DESKTOP_CATEGORY_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("webbrowser",), CATEGORY_BROWSER),
    (("terminalemulator", "terminal"), CATEGORY_TERMINAL),
    (("filemanager",), CATEGORY_FILE_MANAGER),
    (("ide", "development", "debugger", "revisioncontrol"), CATEGORY_DEVELOPMENT),
    (("texteditor",), CATEGORY_EDITOR),
    (("game",), CATEGORY_GAME),
    (("offic", "wordprocessor", "spreadsheet", "presentation", "calendar",
      "database"), CATEGORY_OFFICE),
    (("chat", "instantmessaging", "email", "telephony", "videoconference",
      "network"), CATEGORY_COMMUNICATION),
    (("audiovideo", "audio", "video", "player"), CATEGORY_MEDIA),
    (("graphics", "photography", "2dgraphics", "3dgraphics", "rastergraphics",
      "vectorgraphics"), CATEGORY_IMAGE),
)

#: 关键字启发式（小写子串匹配名称 / 可执行文件名 / 参数；按顺序先命中先得）
_KEYWORD_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    # 系统管理类工具先判「其它」：名字里常含 editor / manager / tools 等字样
    # （如 Registry Editor / Task Manager），不应被后续编辑器等规则吸走
    (CATEGORY_OTHER, (
        "registry editor", "regedit", "注册表编辑器", "taskmgr", "task manager",
        "msconfig", "control.exe", "mmc.exe", "uninstall", "卸载",
    )),
    (CATEGORY_BROWSER, (
        "chrome", "chromium", "msedge", "edge.exe", "firefox", "opera", "brave",
        "safari", "iexplore", "internet explorer", "360se", "360chrome",
        "qqbrowser", "browser", "浏览器",
    )),
    (CATEGORY_DEVELOPMENT, (
        "visual studio", "devenv", "pycharm", "idea", "android studio", "eclipse",
        "xcode", "postman", "github", "gitkraken", "sourcetree",
        "vscode", "开发", "编程",
    )),
    (CATEGORY_EDITOR, (
        "notepad", "记事本", "sublime", "code.exe", "cursor", "vim", "nvim",
        "emacs", "nano", "gedit", "kate", "textedit", "wordpad", "写字板",
        "编辑器", "text editor", "notepad++", "ultraedit",
    )),
    (CATEGORY_TERMINAL, (
        "terminal", "终端", "cmd.exe", "powershell", "pwsh", "mintty", "conhost",
        "konsole", "xterm", "alacritty", "iterm", "kitty", "putty", "windows terminal",
    )),
    (CATEGORY_FILE_MANAGER, (
        "explorer", "资源管理器", "file manager", "filemanager", "nautilus",
        "dolphin", "thunar", "finder", "文件管理",
    )),
    (CATEGORY_MEDIA, (
        "vlc", "mpv", "media player", "wmplayer", "potplayer", "kmplayer",
        "spotify", "itunes", "foobar", "music", "音乐", "网易云", "影视",
        "播放器", "媒体",
    )),
    (CATEGORY_IMAGE, (
        "photoshop", "gimp", "画图", "mspaint", "paint", "图片", "图像", "看图",
        "irfanview", "illustrator", "blender", "3dsmax", "maya", "snipaste",
    )),
    (CATEGORY_OFFICE, (
        "winword", "excel", "powerpoint", "msaccess", "office", "wps",
        "onenote", "acrobat", "acrord32", "pdf", "foxit", "办公", "word",
        "libreoffice",
    )),
    (CATEGORY_COMMUNICATION, (
        "teams", "slack", "discord", "wechat", "微信", "qq", "telegram", "whatsapp",
        "zoom", "skype", "钉钉", "dingtalk", "outlook", "thunderbird", "foxmail",
        "mail", "通讯", "聊天",
    )),
    (CATEGORY_GAME, ("steam", "epic games", "wegame", "游戏", "game")),
)


def normalize_category_name(name: str) -> str | None:
    """把单个类别名 / 别名规范化为标准类别名；未知返回 None。"""
    text = str(name or "").strip()
    if not text:
        return None
    lowered = text.casefold()
    for canonical, aliases in _CATEGORY_ALIASES.items():
        if lowered == canonical.casefold() or lowered in (
                alias.casefold() for alias in aliases):
            return canonical
    return None


def category_names() -> str:
    """可用类别的一行展示文本（英文类别名，含 ``all``；用于错误提示 / hint）。"""
    return " / ".join((CATEGORY_ALL, *CATEGORIES))


def parse_app_type(raw) -> tuple[list[str] | None, str | None]:
    """解析 ``app_type`` 参数，返回 ``(类别列表或 None, 错误文本或 None)``。

    ``None`` 表示不过滤（省略 / 空 / ``all``）；多个类别用逗号 / 顿号 / 分号 /
    斜杠分隔，取并集；任一值未知时返回可读错误（附英文可用类别清单）。
    """
    if raw is None:
        return None, None
    text = str(raw).strip()
    if not text:
        return None, None
    parts = [part.strip() for part in _split_app_types(text) if part.strip()]
    if not parts:
        return None, None
    categories: list[str] = []
    invalid: list[str] = []
    for part in parts:
        canonical = normalize_category_name(part)
        if canonical is None:
            invalid.append(part)
        elif canonical == CATEGORY_ALL:
            return None, None
        elif canonical not in categories:
            categories.append(canonical)
    if invalid:
        return None, (
            f"app_type 取值非法: {', '.join(invalid)}；"
            f"可用值: {category_names()}")
    return categories, None


def _split_app_types(text: str) -> list[str]:
    """按逗号（中英文）/ 顿号 / 分号 / 斜杠切分 ``app_type``。"""
    for sep in ("，", "、", "；", ";", "/"):
        text = text.replace(sep, ",")
    return text.split(",")


def classify_app(name: str, command: str, args: str = "",
                 desktop_categories: Iterable[str] = ()) -> str:
    """给一个应用归类（返回英文标准类别名；都不命中返回 ``other``）。

    Args:
        name: 显示名。
        command: 可执行文件路径。
        args: 启动参数（可包含 ``shell:AppsFolder\\…`` 之类的线索）。
        desktop_categories: Linux ``.desktop`` 的 ``Categories``（标准类别）。
    """
    lowered_cats = [str(item).strip().casefold()
                    for item in (desktop_categories or ()) if str(item).strip()]
    if lowered_cats:
        for keywords, category in _DESKTOP_CATEGORY_RULES:
            for item in lowered_cats:
                if any(keyword in item for keyword in keywords):
                    return category
    basename = str(command or "").replace("\\", "/").rsplit("/", 1)[-1]
    haystack = " ".join((str(name or ""), basename, str(args or ""))).casefold()
    for category, keywords in _KEYWORD_RULES:
        if any(keyword in haystack for keyword in keywords):
            return category
    return CATEGORY_OTHER


__all__ = [
    "CATEGORIES",
    "CATEGORY_ALL",
    "CATEGORY_BROWSER",
    "CATEGORY_COMMUNICATION",
    "CATEGORY_DEVELOPMENT",
    "CATEGORY_EDITOR",
    "CATEGORY_FILE_MANAGER",
    "CATEGORY_GAME",
    "CATEGORY_IMAGE",
    "CATEGORY_MEDIA",
    "CATEGORY_OFFICE",
    "CATEGORY_OTHER",
    "CATEGORY_TERMINAL",
    "category_names",
    "classify_app",
    "normalize_category_name",
    "parse_app_type",
]
