"""配置包 — 配置校验逻辑"""

import math

from .defaults import (
    CONFIG_KEYS, DEFAULTS, REASONING_EFFORT_LEVELS, TEMPERATURE_RANGE,
)


def _derive_rc_fields(key_type):
    """从 CONFIG_KEYS 元数据中派生指定类型的扁平 RC 字段名列表。

    仅返回 rc_path 长度为 1（即 RC 文件顶层键）的条目，
    嵌套路径（如 HTTP 性能配置）由各自模块自行处理。
    """
    return sorted(
        entry["rc_path"][0]
        for entry in CONFIG_KEYS.values()
        if entry["type"] == key_type and len(entry["rc_path"]) == 1
    )


# 模块级派生常量（单次计算，避免 _validate_rc 每次调用重建列表）
_INT_FIELDS = _derive_rc_fields(int)
_FLOAT_FIELDS = _derive_rc_fields(float)
_BOOL_FIELDS = _derive_rc_fields(bool)

# reasoning_effort 允许值域（模块级常量，避免每次 _validate_rc 调用重建）
_REASONING_EFFORT_LEVELS = frozenset(REASONING_EFFORT_LEVELS)


#: 会话标题配置字段规格：``键 → (类型, 最小值, 最大值)``（``bool`` 无区间）。
#: 未知键被丢弃（配置真源 = ``DEFAULTS["session_title"]``）。
_SESSION_TITLE_FIELDS: dict = {
    "enabled": (bool, None, None),
    "target_words": (int, 1, 64),
    "target_cjk_characters": (int, 1, 64),
    "fallback_max_words": (int, 1, 64),
    "fallback_cjk_characters": (int, 1, 64),
    "fallback_max_bytes": (int, 8, 4096),
    "max_title_bytes": (int, 8, 4096),
    "max_input_bytes": (int, 256, 10_000_000),
    "timeout_ms": (int, 500, 600_000),
    "sync_terminal_title": (bool, None, None),
}

#: 文本形式的布尔真值（手工编辑 RC 常见写法）。
_TRUE_TEXT = frozenset({"true", "1", "yes", "on", "y", "t"})


def _clean_session_title(raw) -> dict:
    """清洗 ``session_title`` 配置节：缺字段回退默认、数值夹到合法区间。

    非法值（类型不符 / 无法解析）保留默认值而不是报错——与其它配置节一致：
    配置加载永不失败，坏值最多回退默认行为。

    Args:
        raw: RC 文件中的 ``session_title`` 值（任意类型）。

    Returns:
        完整配置字典（键集合 = ``DEFAULTS["session_title"]`` 的键）。
    """
    base = dict(DEFAULTS.get("session_title") or {})
    if not isinstance(raw, dict):
        return base
    for key, (kind, low, high) in _SESSION_TITLE_FIELDS.items():
        if key not in raw:
            continue
        value = raw[key]
        if kind is bool:
            if isinstance(value, bool):
                base[key] = value
            elif isinstance(value, (int, float)):
                base[key] = bool(value)
            elif isinstance(value, str):
                base[key] = value.strip().lower() in _TRUE_TEXT
            continue
        if isinstance(value, bool):
            continue  # bool 是 int 子类：True/False 不是合法数值配置
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if low is not None and number < low:
            number = low
        if high is not None and number > high:
            number = high
        base[key] = number
    # dsh 约束：回退标题字节上限不得超过「接受任何来源标题」的总上限。
    if int(base.get("fallback_max_bytes", 0)) > int(base.get("max_title_bytes", 0)):
        base["fallback_max_bytes"] = int(base["max_title_bytes"])
    return base


#: ``/loop`` 续跑提词配置字段规格（``键 → (类型, 最小值, 最大值)``）。
#: 输入/输出字节上限字段已移除（2026-10-22 用户需求：不做大小限制）。
_LOOP_PROMPT_FIELDS: dict = {
    "enabled": (bool, None, None),
    "timeout_ms": (int, 500, 600_000),
    "retry_once": (bool, None, None),
}


def _clean_loop_prompt(raw) -> dict:
    """清洗 ``loop_prompt`` 配置节（缺字段回退默认、数值夹到合法区间）。

    与 ``session_title`` 同一约束：配置加载永不失败，坏值最多回退默认行为。

    Args:
        raw: RC 文件中的 ``loop_prompt`` 值（任意类型）。

    Returns:
        完整配置字典（键集合 = ``DEFAULTS["loop_prompt"]`` 的键）。
    """
    raw_default = DEFAULTS.get("loop_prompt")
    base = dict(raw_default) if isinstance(raw_default, dict) else {}
    if not isinstance(raw, dict):
        return base
    # 旧版字节上限字段已移除（2026-10-22 用户需求：输入/输出不做大小限制）：
    # 遗留 RC 键在此清除，避免继续生效或误导用户。
    for legacy_key in ("max_input_bytes", "max_prompt_bytes"):
        raw.pop(legacy_key, None)
    for key, (kind, low, high) in _LOOP_PROMPT_FIELDS.items():
        if key not in raw:
            continue
        value = raw[key]
        if kind is bool:
            if isinstance(value, bool):
                base[key] = value
            elif isinstance(value, (int, float)):
                base[key] = bool(value)
            elif isinstance(value, str):
                base[key] = value.strip().lower() in _TRUE_TEXT
            continue
        if isinstance(value, bool):
            continue  # bool 是 int 子类：True/False 不是合法数值配置
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if low is not None and number < low:
            number = low
        if high is not None and number > high:
            number = high
        base[key] = number
    return base


def _validate_rc(rc):
    """校验配置值类型，无效值回退到默认值

    注（review P3）：嵌套 HTTP 性能配置（``performance.*``，见 CONFIG_KEYS
    rc_path 含 2 段的条目）不做类型校验——其消费方（client_async）读取时
    有类型兜底；如需严格校验需按路径段递归遍历，当前收益低不实施。
    """
    int_fields = _INT_FIELDS
    for field in int_fields:
        if field in rc:
            if isinstance(rc[field], bool):
                rc[field] = DEFAULTS.get(field, 0)
            if not isinstance(rc[field], int):
                try:
                    rc[field] = int(rc[field])
                except (ValueError, TypeError):
                    rc[field] = DEFAULTS.get(field, 0)

    float_fields = _FLOAT_FIELDS
    for field in float_fields:
        if field in rc:
            # bool 是 int 子类：显式排除（True/False 不应作为 float 配置）
            if isinstance(rc[field], bool):
                rc[field] = DEFAULTS.get(field, 1.0)
            elif not isinstance(rc[field], (int, float)):
                try:
                    rc[field] = float(rc[field])
                except (ValueError, TypeError):
                    rc[field] = DEFAULTS.get(field, 1.0)

    bool_fields = _BOOL_FIELDS
    for field in bool_fields:
        if field in rc:
            if isinstance(rc[field], bool):
                continue
            elif isinstance(rc[field], str):
                rc[field] = rc[field].lower() in ("true", "1", "yes", "on")
            elif isinstance(rc[field], int):
                rc[field] = bool(rc[field])
            else:
                rc[field] = DEFAULTS.get(field, True)

    # ── 旧 LLM 访问配置清理（环境变量 CHAT_API_KEY/CHAT_MODEL/CHAT_BASE_URL
    #    /CHAT_LOW_MODEL 与 RC 旧键 api_key/base_url/model/provider/low_model
    #    均已移除）——LLM 访问参数唯一来源 = 模型档案（``model_profiles`` +
    #    ``active_model_profile``）。历史配置文件中的遗留键在此清理，避免
    #    出现两套来源造成的语义分叉。
    for legacy_key in ("models", "api_key", "base_url", "model", "provider", "low_model"):
        rc.pop(legacy_key, None)

    # reasoning_effort 值域校验：非 str 或不在允许集合时回退默认值
    # （_REASONING_EFFORT_LEVELS 为模块级常量，见上方定义）
    if "reasoning_effort" in rc:
        effort = rc["reasoning_effort"]
        if not isinstance(effort, str) or effort.lower() not in _REASONING_EFFORT_LEVELS:
            rc["reasoning_effort"] = DEFAULTS.get("reasoning_effort", "max")
        else:
            rc["reasoning_effort"] = effort.lower()

    # temperature 值域校验：非法类型或超出 [0.0, 2.0] 时回退默认值
    if "temperature" in rc:
        temp = rc["temperature"]
        if isinstance(temp, bool) or not isinstance(temp, (int, float)):
            rc["temperature"] = DEFAULTS.get("temperature", 0.2)
        else:
            temp = float(temp)
            if not (TEMPERATURE_RANGE[0] <= temp <= TEMPERATURE_RANGE[1]):
                rc["temperature"] = DEFAULTS.get("temperature", 0.2)
            else:
                rc["temperature"] = temp

    # ── 旧配置清理（见上方说明）：历史遗留的顶层 models 字段 ──
    rc.pop("models", None)

    # ── 模型档案生成参数清洗（temperature / reasoning_effort）──
    # 档案由 /models 保存时已校验；这里兜底手工编辑 RC 的坏值：非法值置空
    # （= 沿用全局默认），避免请求参数读到 NaN/越界值。
    if "model_profiles" in rc:
        if not isinstance(rc["model_profiles"], (list, tuple)):
            rc["model_profiles"] = []
        else:
            # 多模态读图开关规范化（兼容 bool / 1/0 / yes/on 等手工写法）
            from ._values import normalize_api_type, normalize_multimodal

            cleaned_profiles = []
            for item in rc["model_profiles"]:
                if not isinstance(item, dict):
                    continue
                entry = dict(item)
                temp = entry.get("temperature", "")
                text = "" if temp is None else str(temp).strip()
                if text:
                    try:
                        value = float(text)
                    except (TypeError, ValueError):
                        value = None
                    if (
                        value is None
                        or not math.isfinite(value)
                        or not (TEMPERATURE_RANGE[0] <= value <= TEMPERATURE_RANGE[1])
                    ):
                        text = ""
                entry["temperature"] = text
                effort = entry.get("reasoning_effort", "")
                effort_text = "" if effort is None else str(effort).strip().lower()
                if effort_text and effort_text not in _REASONING_EFFORT_LEVELS:
                    effort_text = ""
                entry["reasoning_effort"] = effort_text
                entry["multimodal"] = normalize_multimodal(entry.get("multimodal", ""))
                # API 类型（2026-12-01 用户需求）：缺失/非法回退默认
                # completions——历史档案无需迁移。
                entry["api_type"] = normalize_api_type(entry.get("api_type", ""))
                cleaned_profiles.append(entry)
            rc["model_profiles"] = cleaned_profiles

    if "multimodal_models" in rc:
        if not isinstance(rc["multimodal_models"], (list, tuple)):
            rc["multimodal_models"] = DEFAULTS.get("multimodal_models", [])
        else:
            rc["multimodal_models"] = [str(m) for m in rc["multimodal_models"]]

    # blender 工具：Blender 可执行文件路径（非字符串 / 空白 → 空串 = 自动探测）
    if "blender_bin" in rc:
        value = rc.get("blender_bin")
        rc["blender_bin"] = value.strip() if isinstance(value, str) else ""

    # MCP 外部工具服务器：非列表回退空列表；有配置时才导入 mcp 包做结构清洗
    # （默认空列表路径零导入开销，避免无 MCP 场景拖慢配置加载）
    if "mcp_servers" in rc:
        if not isinstance(rc["mcp_servers"], (list, tuple)):
            rc["mcp_servers"] = []
        elif rc["mcp_servers"]:
            try:
                from ..mcp.config import validate_mcp_servers
                rc["mcp_servers"] = validate_mcp_servers(rc["mcp_servers"])
            except Exception:
                # mcp 子系统导入失败（依赖缺失等）不应让配置加载崩溃：
                # 退化为结构过滤（仅保留对象条目），副作用是条目不被清洗。
                rc["mcp_servers"] = [c for c in rc["mcp_servers"] if isinstance(c, dict)]

    if "token_prices" in rc:
        if not isinstance(rc["token_prices"], dict):
            rc["token_prices"] = DEFAULTS["token_prices"]
        else:
            cleaned = {}
            for model, prices in rc["token_prices"].items():
                if isinstance(prices, dict) and "input" in prices and "output" in prices:
                    try:
                        entry = {
                            "input": float(prices["input"]),
                            "output": float(prices["output"])
                        }
                        # 保留可选缓存命中价格（缺失时 /usage 回退按 input 全价）
                        if "input_cache_hit" in prices:
                            entry["input_cache_hit"] = float(prices["input_cache_hit"])
                        cleaned[str(model)] = entry
                    except (ValueError, TypeError):
                        continue
            rc["token_prices"] = cleaned

    # 会话标题配置：手工编辑 RC 的坏值在此收敛（缺字段回退默认、数值夹到
    # 合法区间、回退字节上限不得超过标题总上限——dsh 同一约束）。
    rc["session_title"] = _clean_session_title(rc.get("session_title"))
    # /loop 续跑提词配置：同一收敛规则（缺字段回退默认、数值夹到合法区间）。
    rc["loop_prompt"] = _clean_loop_prompt(rc.get("loop_prompt"))

    # 自定义主题配色（/theme 主题选择器编辑功能持久化）：仅保留结构合法的
    # 条目（主题名 → 槽位 → 样式 dict）；颜色取值合法性由主题层解析时兜底，
    # 配置加载永不失败。
    if "custom_themes" in rc:
        raw_themes = rc["custom_themes"]
        if not isinstance(raw_themes, dict):
            rc["custom_themes"] = {}
        else:
            cleaned_themes = {}
            for name, spec in raw_themes.items():
                if not isinstance(name, str) or not name.strip():
                    continue
                if not isinstance(spec, dict):
                    continue
                cleaned_slots = {
                    slot: dict(style_spec)
                    for slot, style_spec in spec.items()
                    if isinstance(slot, str) and isinstance(style_spec, dict)
                }
                if cleaned_slots:
                    cleaned_themes[name.strip()] = cleaned_slots
            rc["custom_themes"] = cleaned_themes

    if rc.get("max_retries", 1) < 0:
        rc["max_retries"] = DEFAULTS["max_retries"]
    # 空响应自动重发上限：0 = 无限、正数 = 有界；负值无意义，回退默认（0）
    if rc.get("empty_response_max_retries", 0) < 0:
        rc["empty_response_max_retries"] = DEFAULTS["empty_response_max_retries"]
    if rc.get("max_context_chars", 1) < 0:
        rc["max_context_chars"] = DEFAULTS["max_context_chars"]
    # auto_force_compress_threshold 为 token 口径阈值：负值无意义，回退默认
    if rc.get("auto_force_compress_threshold", 1) < 0:
        rc["auto_force_compress_threshold"] = DEFAULTS["auto_force_compress_threshold"]

    # token_prices 缺省回退（按当前生效档案的 provider 取内置价表）由
    # ``src/config/__init__.py`` 的 TOKEN_PRICES 惰性键负责——schema 保持零
    # 依赖（不引用 model_profiles，避免 config 包内循环导入）。
    return rc
