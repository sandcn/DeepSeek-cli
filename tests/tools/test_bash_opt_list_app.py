"""bash_opt op=list_app（枚举系统已安装 GUI 应用）契约测试。

覆盖：
- schema / OP_GUIDE 暴露 list_app 与 filter 参数；
- 无需 Agent / task_id 即可执行：不触碰后台任务表、不把任务标记为工具管理；
- 结果结构（count / apps）、filter 透传与回显、空结果提示；
- 后端异常 / 超时 → ok=False 可读错误（不抛异常穿透）；
- display_params 展示；
- select_apps：空名 / 相对命令被丢弃、按 (command, args) 去重、query 子串
  过滤（忽略大小写）、按名称排序；
- 注册表后端注入（resolve_backend）→ list_installed_apps；
- 平台后端纯函数：Windows 盘符路径 ↔ 本地路径、%VAR% 展开；Linux .desktop
  解析 / Exec 字段码 / 过滤规则；macOS .app 包 Info.plist 读取与目录扫描；
- Windows 真机冒烟：开始菜单快捷方式经 COM 解析出真实存在的 .exe / .com。
"""

from __future__ import annotations

import json
import os
import plistlib
import sys
import time

import pytest

from src.tools._bash_opt_schema import OP_GUIDE, build_bash_opt_schema
from src.tools.bash_opt import BashOptFunc


class _Agent:
    """最小 Agent 替身：后台任务表（记录是否被触碰）。"""

    def __init__(self, tasks=None) -> None:
        self._background_tasks = dict(tasks or {})


def _patch_listing(monkeypatch, apps=None, error=None, calls=None):
    """替身 src.tools._app_listing.list_installed_apps。"""
    from src.tools import _app_listing

    def fake(query: str = "", app_type: str = ""):
        if calls is not None:
            calls.append(query)
        if error is not None:
            raise error
        return _app_listing.select_apps(apps or [], query=query, app_type=app_type)

    monkeypatch.setattr(_app_listing, "list_installed_apps", fake)


def _sample_apps():
    from src.tools._app_listing import InstalledApp

    return [
        InstalledApp("Notepad", "/cygdrive/c/Windows/notepad.exe", source="start_menu"),
        InstalledApp("Calculator", "/cygdrive/c/Windows/explorer.exe",
                     args="shell:AppsFolder\\Microsoft.WindowsCalculator_8wekyb3d8bbwe!App",
                     source="start_apps"),
        InstalledApp("Notepad", "/cygdrive/c/Windows/notepad.exe"),  # 重复：去重
    ]


def _execute(func: BashOptFunc, agent=None) -> dict:
    if agent is not None:
        func.set_agent(agent)
    import asyncio

    return json.loads(asyncio.run(func.execute()))


# ── schema / OP_GUIDE ───────────────────────────────────


def test_schema_exposes_list_app_and_filter() -> None:
    schema = build_bash_opt_schema()
    item_props = schema["function"]["parameters"]["properties"]["ops"]["items"]["properties"]
    assert "list_app" in item_props["op"]["enum"]
    assert item_props["filter"]["type"] == "string"
    assert "list_app" in item_props["filter"]["description"]
    assert "list_app" in schema["function"]["description"]
    assert "list_app" in OP_GUIDE
    assert '"op":"list_app"' in OP_GUIDE["list_app"]["usage"]
    assert OP_GUIDE["list_app"]["counter"].strip()


def test_list_app_is_taskless_and_not_managed() -> None:
    assert "list_app" in BashOptFunc._TASKLESS_OPS
    assert "list_app" not in BashOptFunc._MANAGED_OPS


# ── 执行：无需 agent / task_id ───────────────────────────


def test_list_app_runs_without_agent_or_task_id(monkeypatch) -> None:
    _patch_listing(monkeypatch, apps=_sample_apps())
    func = BashOptFunc(ops=[{"op": "list_app"}])
    payload = _execute(func)  # 不 set_agent：与后台任务无关，不得要求 Agent 上下文

    item = payload["results"][0]
    assert item["op"] == "list_app" and item["ok"] is True
    assert item["count"] == 2
    names = [app["name"] for app in item["apps"]]
    assert names == ["Calculator", "Notepad"]
    notepad = next(app for app in item["apps"] if app["name"] == "Notepad")
    assert notepad["command"] == "/cygdrive/c/Windows/notepad.exe"
    assert "args" not in notepad  # 空 args 不输出
    calculator = next(app for app in item["apps"] if app["name"] == "Calculator")
    assert calculator["command"].startswith("/")
    assert calculator["args"].startswith("shell:AppsFolder\\")
    assert "hint" in item and "command" in item["hint"]


def test_list_app_does_not_touch_background_tasks(monkeypatch) -> None:
    _patch_listing(monkeypatch, apps=_sample_apps())
    agent = _Agent({"bg-1": {"pid": 4242}})
    func = BashOptFunc(task_id="bg-1", ops=[{"op": "list_app"}])
    payload = _execute(func, agent)

    item = payload["results"][0]
    assert item["ok"] is True
    # 任务表未被改动、任务未被标记为工具管理（顶层 task_id 只是入参回显）
    assert "bg-1" in agent._background_tasks
    assert "managed_by_tool" not in agent._background_tasks["bg-1"]
    assert payload["task_id"] == "bg-1"


def test_list_app_filter_is_forwarded_and_echoed(monkeypatch) -> None:
    calls: list[str] = []
    _patch_listing(monkeypatch, apps=_sample_apps(), calls=calls)
    func = BashOptFunc(ops=[{"op": "list_app", "filter": "note"}])
    item = _execute(func)["results"][0]

    assert calls == ["note"]
    assert item["filter"] == "note"
    assert [app["name"] for app in item["apps"]] == ["Notepad"]


def test_list_app_no_match_hint(monkeypatch) -> None:
    _patch_listing(monkeypatch, apps=_sample_apps())
    func = BashOptFunc(ops=[{"op": "list_app", "filter": "zzz-no-such-app"}])
    item = _execute(func)["results"][0]
    assert item["ok"] is True and item["count"] == 0 and item["apps"] == []
    assert "zzz-no-such-app" in item["hint"]


def test_list_app_backend_error_returns_readable_error(monkeypatch) -> None:
    from src.tools._app_listing import AppListingError

    _patch_listing(monkeypatch, error=AppListingError("当前平台没有可用后端"))
    func = BashOptFunc(ops=[{"op": "list_app"}])
    item = _execute(func)["results"][0]
    assert item["op"] == "list_app" and item["ok"] is False
    assert "list_app 失败" in item["error"]
    assert "当前平台没有可用后端" in item["error"]


def test_list_app_timeout_returns_readable_error(monkeypatch) -> None:
    from src.tools import _app_listing

    def slow(query: str = "", app_type: str = ""):
        time.sleep(0.5)
        return []

    monkeypatch.setattr(_app_listing, "list_installed_apps", slow)
    monkeypatch.setattr(BashOptFunc, "_APP_LIST_TIMEOUT", 0.05)
    func = BashOptFunc(ops=[{"op": "list_app"}])
    item = _execute(func)["results"][0]
    assert item["ok"] is False
    assert "list_app 超时" in item["error"]


def test_list_app_error_stops_remaining_ops(monkeypatch) -> None:
    from src.tools._app_listing import AppListingError

    _patch_listing(monkeypatch, error=AppListingError("boom"))
    agent = _Agent({"bg-1": {"read_buffer": "x\n"}})
    func = BashOptFunc(task_id="bg-1", ops=[
        {"op": "list_app"},
        {"op": "read"},
    ])
    payload = _execute(func, agent)
    assert len(payload["results"]) == 1
    assert payload["results"][0]["ok"] is False


def test_list_app_app_type_filters_by_category(monkeypatch) -> None:
    """app_type 按类别过滤：只返回该类别的应用，且结果带英文 category 字段。"""
    _patch_listing(monkeypatch, apps=_sample_apps())
    func = BashOptFunc(ops=[{"op": "list_app", "app_type": "editor"}])
    item = _execute(func)["results"][0]
    assert item["ok"] is True
    assert item["app_type"] == "editor"
    assert [app["name"] for app in item["apps"]] == ["Notepad"]
    assert all(app["category"] == "editor" for app in item["apps"])


def test_list_app_app_type_all_and_aliases(monkeypatch) -> None:
    """all / 省略等价于不过滤；browser 与 web 等同义。"""
    from src.tools._app_listing import InstalledApp

    browser_apps = [
        InstalledApp("Google Chrome", "/opt/google/chrome/chrome"),
        InstalledApp("Notepad", "/cygdrive/c/Windows/notepad.exe"),
    ]
    _patch_listing(monkeypatch, apps=browser_apps)
    for app_type in ("all", ""):
        item = _execute(BashOptFunc(ops=[{"op": "list_app", "app_type": app_type}]))["results"][0]
        assert item["count"] == 2
        assert item.get("app_type", "") == app_type
    for app_type in ("browser", "BROWSER", "web"):
        item = _execute(BashOptFunc(ops=[{"op": "list_app", "app_type": app_type}]))["results"][0]
        assert [app["name"] for app in item["apps"]] == ["Google Chrome"]
        assert item["apps"][0]["category"] == "browser"


def test_list_app_app_type_multiple_categories_union(monkeypatch) -> None:
    """多个类别用逗号 / 分号 / 斜杠分隔取并集。"""
    from src.tools._app_listing import InstalledApp

    _patch_listing(monkeypatch, apps=[
        InstalledApp("Google Chrome", "/opt/google/chrome/chrome"),
        InstalledApp("Notepad", "/cygdrive/c/Windows/notepad.exe"),
        InstalledApp("Steam", "/opt/steam/steam"),
    ])
    for app_type in ("browser,editor", "browser;editor", "browser/editor"):
        item = _execute(BashOptFunc(ops=[{"op": "list_app", "app_type": app_type}]))["results"][0]
        assert sorted(app["name"] for app in item["apps"]) == ["Google Chrome", "Notepad"]


def test_list_app_app_type_other_returns_unclassified(monkeypatch) -> None:
    """app_type=other 只返回未归入任何具体类别的应用。"""
    from src.tools._app_listing import InstalledApp

    _patch_listing(monkeypatch, apps=[
        InstalledApp("Notepad", "/cygdrive/c/Windows/notepad.exe"),
        InstalledApp("WeirdTool", "/opt/weird/weirdtool"),
    ])
    item = _execute(BashOptFunc(ops=[{"op": "list_app", "app_type": "other"}]))["results"][0]
    assert [app["name"] for app in item["apps"]] == ["WeirdTool"]
    assert item["apps"][0]["category"] == "other"


def test_list_app_app_type_invalid_returns_readable_error(monkeypatch) -> None:
    from src.tools._app_listing import AppListingError

    _patch_listing(monkeypatch, error=AppListingError(
        "app_type 取值非法: 不存在；可用值: all / browser / editor"))
    item = _execute(BashOptFunc(ops=[{"op": "list_app", "app_type": "不存在"}]))["results"][0]
    assert item["ok"] is False
    assert "app_type 取值非法" in item["error"]
    assert "browser" in item["error"]


def test_list_app_app_type_no_match_hint_lists_categories(monkeypatch) -> None:
    """有 app_type 但无结果：hint 给出可用类别清单（英文名）。"""
    _patch_listing(monkeypatch, apps=_sample_apps())
    item = _execute(BashOptFunc(ops=[{"op": "list_app", "app_type": "game"}]))["results"][0]
    assert item["ok"] is True and item["count"] == 0
    assert "可用类别" in item["hint"] and "browser" in item["hint"]


def test_list_app_app_type_and_filter_combined(monkeypatch) -> None:
    """app_type 与 filter 同时生效（取交集）。"""
    from src.tools._app_listing import InstalledApp

    _patch_listing(monkeypatch, apps=[
        InstalledApp("Google Chrome", "/opt/google/chrome/chrome"),
        InstalledApp("Chromium Test Tool", "/opt/tool/tool"),
        InstalledApp("Notepad", "/cygdrive/c/Windows/notepad.exe"),
    ])
    # filter=chrome 只命中 Google Chrome（Chromium 名字里没有 chrome），且它归 browser
    item = _execute(BashOptFunc(ops=[
        {"op": "list_app", "app_type": "browser", "filter": "chrome"}]))["results"][0]
    assert [app["name"] for app in item["apps"]] == ["Google Chrome"]
    item = _execute(BashOptFunc(ops=[
        {"op": "list_app", "app_type": "editor", "filter": "chrome"}]))["results"][0]
    assert item["count"] == 0
    assert "app_type='editor'" in item["hint"] and "filter='chrome'" in item["hint"]


def test_list_app_default_result_includes_category(monkeypatch) -> None:
    """不传 app_type 时结果项也带 category（英文类别名，由 select_apps 统一填充）。"""
    _patch_listing(monkeypatch, apps=_sample_apps())
    item = _execute(BashOptFunc(ops=[{"op": "list_app"}]))["results"][0]
    by_name = {app["name"]: app for app in item["apps"]}
    assert by_name["Notepad"]["category"] == "editor"
    assert by_name["Calculator"]["category"] == "file_manager"  # explorer.exe
    # 类别值一律英文（不含中文）
    assert all(app["category"].isascii() for app in item["apps"])


# ── categories：分类器与 app_type 解析 ────────────────────


def test_classify_app_keyword_heuristics() -> None:
    from src.tools._app_listing import categories as cats

    cases = [
        ("Google Chrome", r"C:\Program Files\Google\Chrome\Application\chrome.exe", "", cats.CATEGORY_BROWSER),
        ("Microsoft Edge", "/usr/bin/msedge.exe", "", cats.CATEGORY_BROWSER),
        ("福昕阅读器", "/opt/foxit/foxit.exe", "", cats.CATEGORY_OFFICE),
        ("Notepad", r"C:\Windows\notepad.exe", "", cats.CATEGORY_EDITOR),
        ("Visual Studio Code", "/usr/share/code/code", "", cats.CATEGORY_DEVELOPMENT),
        ("Windows Terminal", "/usr/bin/wt.exe", "", cats.CATEGORY_TERMINAL),
        ("文件资源管理器", r"C:\Windows\explorer.exe", "", cats.CATEGORY_FILE_MANAGER),
        ("VLC media player", "/usr/bin/vlc", "", cats.CATEGORY_MEDIA),
        ("画图", r"C:\Windows\System32\mspaint.exe", "", cats.CATEGORY_IMAGE),
        ("微信", "/opt/wechat/wechat", "", cats.CATEGORY_COMMUNICATION),
        ("Steam", "/opt/steam/steam", "", cats.CATEGORY_GAME),
        # 系统管理工具名字含 editor / manager 也不被编辑器等规则吸走
        ("Registry Editor", r"C:\Windows\regedit.exe", "", cats.CATEGORY_OTHER),
        ("Unknown Widget", "/opt/widget/widget", "", cats.CATEGORY_OTHER),
        # 打包应用：args 里的 shell:AppsFolder 也可作为线索
        ("Calculator", "/usr/bin/explorer.exe",
         "shell:AppsFolder\\Microsoft.WindowsCalculator_8wekyb3d8bbwe!App",
         cats.CATEGORY_FILE_MANAGER),
    ]
    for name, command, args, expected in cases:
        assert cats.classify_app(name, command, args) == expected, name


def test_classify_app_prefers_desktop_categories() -> None:
    from src.tools._app_listing import categories as cats

    # .desktop Categories 优先于关键字（即便名字里有 browser 字样）
    assert cats.classify_app(
        "Browser Demo", "/opt/demo/browser", "",
        desktop_categories=("Development", "IDE")) == cats.CATEGORY_DEVELOPMENT
    assert cats.classify_app(
        "Whatever", "/opt/x/x", "", desktop_categories=("WebBrowser",)) == cats.CATEGORY_BROWSER
    assert cats.classify_app(
        "Whatever", "/opt/x/x", "", desktop_categories=("TextEditor",)) == cats.CATEGORY_EDITOR
    assert cats.classify_app(
        "Whatever", "/opt/x/x", "", desktop_categories=("TerminalEmulator",)) == cats.CATEGORY_TERMINAL
    # 未识别的 Categories 回退关键字
    assert cats.classify_app(
        "Notepad", "/usr/bin/notepad", "", desktop_categories=("X-Custom",)) == cats.CATEGORY_EDITOR


def test_parse_app_type_variants() -> None:
    from src.tools._app_listing.categories import parse_app_type

    assert parse_app_type(None) == (None, None)
    assert parse_app_type("") == (None, None)
    assert parse_app_type("all") == (None, None)
    assert parse_app_type("ALL") == (None, None)
    assert parse_app_type("all,browser") == (None, None)  # 含 all → 不过滤
    assert parse_app_type("browser") == (["browser"], None)
    assert parse_app_type("browser,editor") == (["browser", "editor"], None)
    assert parse_app_type("browser，editor") == (["browser", "editor"], None)
    assert parse_app_type("browser / editor") == (["browser", "editor"], None)
    assert parse_app_type("file_manager") == (["file_manager"], None)
    assert parse_app_type("FileManager") == (["file_manager"], None)
    assert parse_app_type("other") == (["other"], None)
    # 中文写法仅作输入兼容，规范化结果仍是英文标识
    assert parse_app_type("浏览器") == (["browser"], None)
    assert parse_app_type("其它") == (["other"], None)
    cats, error = parse_app_type("browser,乱写")
    assert cats is None and "乱写" in error and "browser" in error


def test_category_constants_are_english_identifiers() -> None:
    """类别名一律英文小写下划线（不含中文），且 all 不在 CATEGORIES 里。"""
    from src.tools._app_listing import categories as cats

    assert cats.CATEGORY_ALL == "all"
    assert cats.CATEGORY_ALL not in cats.CATEGORIES
    for name in cats.CATEGORIES:
        assert name.isascii() and name == name.lower()
        assert " " not in name
    assert cats.category_names().split(" / ") == ["all", *cats.CATEGORIES]


def test_select_apps_app_type_filter_and_category_fill() -> None:
    from src.tools._app_listing import AppListingError, InstalledApp, select_apps

    apps = [
        InstalledApp("Google Chrome", "/opt/google/chrome/chrome"),
        InstalledApp("Notepad", "/usr/bin/notepad"),
        InstalledApp("Widget", "/opt/widget/widget"),
    ]
    browsers = select_apps(apps, app_type="browser")
    assert [(a.name, a.category) for a in browsers] == [("Google Chrome", "browser")]
    others = select_apps(apps, app_type="other")
    assert [(a.name, a.category) for a in others] == [("Widget", "other")]
    with pytest.raises(AppListingError):
        select_apps(apps, app_type="乱写")


def test_list_installed_apps_passes_app_type() -> None:
    from src.tools import _app_listing

    class _Backend:
        name = "fake-category-backend"

        def supports(self) -> bool:
            return True

        def list_apps(self):
            return [
                _app_listing.InstalledApp("Google Chrome", "/opt/chrome/chrome"),
                _app_listing.InstalledApp("Notepad", "/usr/bin/notepad"),
            ]

    undo = _app_listing.register_backend(_Backend(), prepend=True)
    try:
        apps = _app_listing.list_installed_apps(app_type="editor")
        with pytest.raises(_app_listing.AppListingError):
            _app_listing.list_installed_apps(app_type="乱写")
    finally:
        undo()
    assert [(a.name, a.category) for a in apps] == [("Notepad", "editor")]


def test_desktop_entry_carries_categories(tmp_path) -> None:
    from src.tools._app_listing.linux import desktop_entry_to_app

    path = tmp_path / "browser.desktop"
    path.write_text(
        "[Desktop Entry]\nType=Application\nName=Web Demo\n"
        f"Exec={sys.executable} %U\nCategories=Network;WebBrowser;\n",
        encoding="utf-8")
    app = desktop_entry_to_app(str(path))
    assert app is not None
    assert app.categories == ("Network", "WebBrowser")
    from src.tools._app_listing import select_apps

    selected = select_apps([app], app_type="browser")
    assert [a.category for a in selected] == ["browser"]


def test_display_params_list_app() -> None:
    assert BashOptFunc.display_params(
        {"task_id": "bg-1", "ops": [{"op": "list_app"}]}) == "'list_app'"
    assert BashOptFunc.display_params(
        {"ops": [{"op": "list_app", "filter": "chrome"}]}) == "'list_app chrome'"
    assert BashOptFunc.display_params(
        {"ops": [{"op": "list_app", "app_type": "browser"}]}) == "'list_app app_type=browser'"
    assert BashOptFunc.display_params(
        {"ops": [{"op": "list_app", "app_type": "editor", "filter": "code"}]}
    ) == "'list_app app_type=editor code'"


# ── select_apps / 注册表 ─────────────────────────────────


def test_select_apps_filters_dedupes_filters_and_sorts() -> None:
    from src.tools._app_listing import InstalledApp, select_apps

    apps = [
        InstalledApp("", "/usr/bin/empty-name"),
        InstalledApp("Relative", "relative/cmd"),
        InstalledApp("Zed", "/usr/bin/zed"),
        InstalledApp("alpha", "/usr/bin/alpha"),
        InstalledApp("Alpha Duplicate", "/usr/bin/alpha"),  # 同 command+args → 去重
        InstalledApp("Explorer A", "/usr/bin/explorer", args="shell:A"),
        InstalledApp("Explorer B", "/usr/bin/explorer", args="shell:B"),  # args 不同 → 保留
        InstalledApp("Windows", r"C:\Program Files\Win\win.exe"),
    ]
    selected = select_apps(apps)
    assert [(a.name, a.command) for a in selected] == [
        ("alpha", "/usr/bin/alpha"),
        ("Explorer A", "/usr/bin/explorer"),
        ("Explorer B", "/usr/bin/explorer"),
        ("Windows", r"C:\Program Files\Win\win.exe"),
        ("Zed", "/usr/bin/zed"),
    ]
    # query 忽略大小写，匹配名称或命令
    assert [a.name for a in select_apps(apps, "EXPLORER")] == ["Explorer A", "Explorer B"]
    assert [a.name for a in select_apps(apps, "win.exe")] == ["Windows"]
    assert select_apps(apps, "no-such") == []


def test_installed_app_to_dict_omits_empty_fields() -> None:
    from src.tools._app_listing import InstalledApp

    assert InstalledApp("Demo", "/opt/demo/demo").to_dict() == {
        "name": "Demo", "command": "/opt/demo/demo"}
    assert InstalledApp("Demo", "/opt/demo/demo", args="--x", source="s").to_dict() == {
        "name": "Demo", "command": "/opt/demo/demo", "args": "--x", "source": "s"}


def test_list_installed_apps_uses_first_supporting_backend() -> None:
    from src.tools import _app_listing

    class _FakeBackend:
        name = "fake-list-backend"

        def supports(self) -> bool:
            return True

        def list_apps(self):
            return [
                _app_listing.InstalledApp("Demo", "/opt/demo/demo"),
                _app_listing.InstalledApp("Demo Again", "/opt/demo/demo"),
            ]

    undo = _app_listing.register_backend(_FakeBackend(), prepend=True)
    try:
        apps = _app_listing.list_installed_apps()
    finally:
        undo()
    assert [(a.name, a.command) for a in apps] == [("Demo", "/opt/demo/demo")]


def test_list_installed_apps_backend_exception_becomes_app_listing_error(monkeypatch) -> None:
    from src.tools import _app_listing

    class _BrokenBackend:
        name = "broken"

        def supports(self) -> bool:
            return True

        def list_apps(self):
            raise OSError("扫描失败")

    undo = _app_listing.register_backend(_BrokenBackend(), prepend=True)
    try:
        with pytest.raises(_app_listing.AppListingError) as excinfo:
            _app_listing.list_installed_apps()
    finally:
        undo()
    assert "broken" in str(excinfo.value) and "扫描失败" in str(excinfo.value)


# ── Windows 路径工具（纯函数） ────────────────────────────


def test_windows_to_local_path_by_platform() -> None:
    from src.tools._app_listing.windows import windows_to_local_path

    raw = r"C:\Program Files\Foo Bar\foo.exe"
    assert windows_to_local_path(raw, "cygwin") == "/cygdrive/c/Program Files/Foo Bar/foo.exe"
    assert windows_to_local_path(raw, "msys") == "/c/Program Files/Foo Bar/foo.exe"
    assert windows_to_local_path(raw, "win32") == raw
    assert windows_to_local_path(f'"{raw}"', "win32") == raw
    assert windows_to_local_path("", "cygwin") == ""
    # 非盘符路径（UNC / 已转换路径）原样返回
    assert windows_to_local_path(r"\\server\share\a.exe", "cygwin") == r"\\server\share\a.exe"
    assert windows_to_local_path("/usr/bin/a", "cygwin") == "/usr/bin/a"


def test_local_to_windows_path_for_com_load() -> None:
    from src.tools._app_listing.windows import local_to_windows_path

    assert local_to_windows_path("/cygdrive/c/ProgramData/x.lnk") == r"C:\ProgramData\x.lnk"
    assert local_to_windows_path("/c/ProgramData/x.lnk") == r"C:\ProgramData\x.lnk"
    assert local_to_windows_path(r"D:\a\b.lnk") == r"D:\a\b.lnk"


def test_expand_windows_env(monkeypatch) -> None:
    from src.tools._app_listing.windows import expand_windows_env

    monkeypatch.setenv("ProgramFiles(x86)", r"C:\Program Files (x86)")
    assert expand_windows_env(r"%ProgramFiles(x86)%\App\app.exe") == r"C:\Program Files (x86)\App\app.exe"
    assert expand_windows_env(r"%NO_SUCH_VAR_XYZ%\app.exe") == r"%NO_SUCH_VAR_XYZ%\app.exe"


def test_windows_to_local_path_default_platform_uses_current() -> None:
    from src.tools._app_listing.windows import windows_to_local_path

    result = windows_to_local_path(r"C:\Windows\notepad.exe")
    if (sys.platform or "").lower().startswith("cygwin"):
        assert result == "/cygdrive/c/Windows/notepad.exe"
    elif (sys.platform or "").lower().startswith("msys"):
        assert result == "/c/Windows/notepad.exe"
    else:
        assert result == r"C:\Windows\notepad.exe"


# ── Linux .desktop 解析 ─────────────────────────────────


def test_parse_desktop_entry_ignores_other_sections_and_comments() -> None:
    from src.tools._app_listing.linux import parse_desktop_entry

    entries = parse_desktop_entry(
        "# comment\n"
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Demo\n"
        "Name=Second\n"
        "Exec=demo %U\n"
        "[Desktop Action Foo]\n"
        "Name=Action\n"
        "Exec=other\n"
    )
    assert entries["Type"] == "Application"
    assert entries["Name"] == "Demo"  # 同名键保留首个，且不读其它段
    assert entries["Exec"] == "demo %U"


def test_parse_exec_strips_field_codes_and_env_prefix() -> None:
    from src.tools._app_listing.linux import parse_exec

    command, args = parse_exec(
        f"env BAMF_DESKTOP_FILE_HINT=%k FOO=1 {sys.executable} --flag %U %f")
    assert command == os.path.abspath(sys.executable)
    assert args == "--flag"
    # 带空格的参数按 shell 规则加引号
    command, args = parse_exec(f'{sys.executable} --name "a b"')
    assert command == os.path.abspath(sys.executable)
    assert args == "--name 'a b'"


def test_parse_exec_rejects_missing_or_relative_unknown_command() -> None:
    from src.tools._app_listing.linux import parse_exec

    assert parse_exec("") is None
    assert parse_exec("definitely_no_such_command_xyz %U") is None
    assert parse_exec("/no/such/file/app %U") is None
    assert parse_exec('unterminated "quote') is None


def test_desktop_entry_to_app_filters_non_gui(tmp_path) -> None:
    from src.tools._app_listing.linux import desktop_entry_to_app

    def _write(name: str, body: str) -> str:
        path = tmp_path / name
        path.write_text(body, encoding="utf-8")
        return str(path)

    app_path = _write("demo.desktop",
                      f"[Desktop Entry]\nType=Application\nName=Demo\nExec={sys.executable} --x %U\n")
    app = desktop_entry_to_app(app_path)
    assert app is not None
    assert (app.name, app.command, app.args, app.source) == (
        "Demo", os.path.abspath(sys.executable), "--x", "desktop_entry")

    assert desktop_entry_to_app(_write(
        "hidden.desktop",
        f"[Desktop Entry]\nType=Application\nName=H\nNoDisplay=true\nExec={sys.executable}\n")) is None
    assert desktop_entry_to_app(_write(
        "terminal.desktop",
        f"[Desktop Entry]\nType=Application\nName=T\nTerminal=true\nExec={sys.executable}\n")) is None
    assert desktop_entry_to_app(_write(
        "link.desktop",
        "[Desktop Entry]\nType=Link\nName=L\nExec=/bin/sh\n")) is None


def test_linux_backend_scans_dirs(monkeypatch, tmp_path) -> None:
    from src.tools._app_listing import linux as linux_mod

    (tmp_path / "demo.desktop").write_text(
        f"[Desktop Entry]\nType=Application\nName=Demo\nExec={sys.executable} %U\n",
        encoding="utf-8")
    (tmp_path / "not-app.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr(linux_mod, "desktop_dirs", lambda: [str(tmp_path)])
    apps = linux_mod.LinuxAppBackend().list_apps()
    assert [app.name for app in apps] == ["Demo"]
    assert apps[0].command == os.path.abspath(sys.executable)


def test_linux_localized_value_prefers_locale(monkeypatch) -> None:
    from src.tools._app_listing import linux as linux_mod

    monkeypatch.setenv("LC_ALL", "zh_CN.UTF-8")
    monkeypatch.setenv("LANG", "zh_CN.UTF-8")
    entries = {"Name": "Demo", "Name[zh_CN]": "演示"}
    assert linux_mod.localized_value(entries, "Name") == "演示"
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    assert linux_mod.localized_value(entries, "Name") == "Demo"
    assert linux_mod.localized_value({}, "Name") == ""


# ── macOS .app 包 ───────────────────────────────────────


def _make_app_bundle(root, name: str, *, executable: str = "Demo",
                     display_name: str = "Demo App") -> str:
    bundle = root / f"{name}.app"
    contents = bundle / "Contents"
    (contents / "MacOS").mkdir(parents=True)
    info = {"CFBundleDisplayName": display_name, "CFBundleExecutable": executable}
    with open(contents / "Info.plist", "wb") as handle:
        plistlib.dump(info, handle)
    if executable:
        exe = contents / "MacOS" / executable
        exe.write_text("#!/bin/sh\n", encoding="utf-8")
        exe.chmod(0o755)
    return str(bundle)


def test_macos_read_bundle_info_and_fallback(tmp_path, monkeypatch) -> None:
    from src.tools._app_listing import macos as macos_mod

    bundle = _make_app_bundle(tmp_path, "Demo")
    name, executable = macos_mod.read_bundle_info(bundle)
    assert name == "Demo App"
    assert executable == os.path.join(bundle, "Contents", "MacOS", "Demo")
    app = macos_mod.bundle_to_app(bundle)
    assert app is not None and app.source == "applications"
    assert app.command == executable and app.args == ""

    # 包里没有可执行文件时回退 /usr/bin/open <app>（把常量指到临时文件以稳定测试）
    fake_open = tmp_path / "open"
    fake_open.write_text("", encoding="utf-8")
    monkeypatch.setattr(macos_mod, "_OPEN_COMMAND", str(fake_open))
    missing_exe = _make_app_bundle(tmp_path / "other", "NoExe", executable="", display_name="No Exe")
    fallback = macos_mod.bundle_to_app(missing_exe)
    assert fallback is not None
    assert fallback.command == str(fake_open)
    assert missing_exe in fallback.args


def test_macos_iter_app_bundles_includes_nested_and_skips_hidden(tmp_path) -> None:
    from src.tools._app_listing import macos as macos_mod

    outer = _make_app_bundle(tmp_path, "Outer")
    nested_root = tmp_path / "Utilities"
    nested_root.mkdir()
    nested = _make_app_bundle(nested_root, "Nested", executable="Nested", display_name="Nested")
    hidden_root = tmp_path / ".hidden"
    hidden_root.mkdir()
    _make_app_bundle(hidden_root, "Hidden")

    bundles = macos_mod.iter_app_bundles([str(tmp_path)])
    assert outer in bundles
    assert nested in bundles
    assert all("Hidden" not in item for item in bundles)
    # 不进入 .app 包内部（包里不会再有别的 .app 被展开）
    assert all(item.count(".app") == 1 for item in bundles)


# ── Windows 真机冒烟（开始菜单 COM 解析） ────────────────


def _is_windows() -> bool:
    from src.tools._screenshot.winapi import is_windows_platform

    return is_windows_platform()


@pytest.mark.skipif(not _is_windows(), reason="仅 Windows 平台验证开始菜单快捷方式枚举")
def test_windows_shortcut_enumeration_returns_real_executables() -> None:
    from src.tools._app_listing.windows import (
        _shortcut_apps,
        iter_shortcut_files,
        start_menu_dirs,
    )

    files = list(iter_shortcut_files(start_menu_dirs()))
    if not files:
        pytest.skip("当前环境没有开始菜单快捷方式")
    apps = _shortcut_apps()
    assert apps, "开始菜单存在快捷方式但未解析出任何可启动应用"
    for app in apps:
        assert app.name.strip()
        assert os.path.isabs(app.command)
        assert os.path.isfile(app.command)
        assert app.command.lower().endswith((".exe", ".com"))
        assert app.source == "start_menu"
