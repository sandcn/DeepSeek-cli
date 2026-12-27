"""主 Agent 运行模式与静态提词契约测试。

守护「空 / 简单 / 标准」三模式的真实语义：三者是**三种提词范式**，不是
规则量递增的三档——`empty` 为单体完整规则集（规则完整、默认禁止子代理）、`simple` 为
命令式精简规则集（最小）、`standard` 为子代理编排范式。

同时锁定两处已修复的规则文本矛盾（防回归）：
  - 「零落盘时不得声明完成」与「纯问答/审查轮以结论完整为标准」互相否定；
  - 条款自述「裁决层级次于安全红线」与唯一阶梯（含第零条/实现完整性红线）不一致。

并锁定空模式第二轮审计的修复项：空选择以 `action` 字段裁决、计划项跨轮口径、
回滚与基线可执行、提问口子覆盖版本控制写操作、元文件注入事实、无图形证据形态、
输出按改动规模分级。

并锁定空模式后续审计的修复项：提问口子收敛为唯一清单、`action=empty` 属调用错误、
补测试作为受控第二次落盘、基线可选、git / 远程命令的 bash 通道、提词例外范围、
元文件注入事实细化，以及行号型交叉引用改为章节名。

并锁定空模式章节命名口径：标题不带数字编号（不用「2.1」式命名），
交叉引用一律按章节名称闭环，避免编号随改稿漂移。

并锁定空模式第三轮审计的修复项：跨层阶梯、`push` 默认项取「推送」（push 是默认推送的）
与不可逆远程操作的安全侧、`custom` 语义、新建文件写前检查、破坏性修复项拆分、
测试框架完成口径、
悬空章节引用与 `.bak` 快照提交边界。

并锁定空模式第七章「正例 / 反例对照」与正文判据的一致性（示例不得顶掉条款）。

并锁定空模式「输出语言」条款：思考与回答都强制中文，同时保留代码 / 命令 /
报错原文与安全红线脱敏要求的例外。

并锁定空模式「遇错重试无次数上限」条款：先分析错误根因，再选择重试或换方法，
次数不设上限，直到错误真正解决并复验通过；仅根因客观不可达时如实报告。

并锁定空模式「完成计划项才一次性输出总结」的交付时序：计划项全部落地并验证
通过后一次性输出总结；未完成或仍有未验证项时只给进度说明与未完成清单，
不得输出结论性总结，分次进度汇报不构成总结。

并锁定空模式未完成清单的长上下文全量口径：未完成清单汇总从会话开始到本次
回复结束的全部未结清项，不得只列本轮新增的增量未完成项。

并锁定空模式「新增 / 修改代码须可维护、可改进、需求对齐并实现完整」条款：职责单一与
边界清晰、复用既有实现与抽象、接口向后可扩展但不过度设计，需求逐条对齐且禁止降级实现，
实现完整性覆盖需求、计划项与同一根因下的全部调用方与边界，且不得借可维护性 / 实现完整性
扩大重构范围。

并锁定空模式的修复层级口径：上层与底层都能修同一缺陷时一律改底层（根因层），
仅在底层不可改或会破坏既有对外契约时改上层并写明理由；改底层须核对全部调用方与边界，
授权范围外先申请扩权。

并锁定空模式「修改前发现与现有逻辑冲突」的提问口子：落盘前一次列全全部冲突点，
同一轮并发 `user_select` 让用户选择是否解决，禁止先改后问 / 边改边逐个问 / 自行绕过。

并锁定空模式「需求方向选择必须弹 `user_select`」的提问形态：⑥ 类决策点与并发问齐
条款都禁止只用纯文本提问；「纯文本答复同样有效」只约束用户答复形态，不约束模型提问形态。

并锁定空模式的「强制前置闸门」：只要任务涉及代码，必须先一次性输出从程序入口起的
全量调用链，之后才允许开始分析或做修复 / 修改；未出链先分析或先落盘一律按流程违规处理。

并锁定空模式「链 → 计划 → 执行」的三步强制顺序：先一次性输出从程序入口起的全量调用链，
再依据该链一次性列出编号计划，最后按编号计划落盘并验证；未出链不得列计划，未列计划
不得落盘。
"""

from __future__ import annotations

import re

import pytest

from src.prompt_builder import builder
from src.prompt_builder.modes import DEFAULT_MODE, mode_order, resolve_mode_export

#: 模式 → (提词文件名, 该范式的身份标记)
MODE_PROMPTS = (
    ("empty", "prompts_export_main_empty", "第零条禁令"),
    ("simple", "prompts_export_main_simple", "强势禁止"),
    ("standard", "prompts_export_main", "Agent 总览"),
)


def test_default_mode_is_empty() -> None:
    assert DEFAULT_MODE == "empty"
    assert builder.get_mode() == "empty"


def test_mode_cycle_order_is_empty_simple_standard() -> None:
    assert mode_order() == ["empty", "simple", "standard"]


@pytest.mark.parametrize(("mode", "export", "_marker"), MODE_PROMPTS)
def test_mode_export_mapping(mode: str, export: str, _marker: str) -> None:
    assert resolve_mode_export(mode) == export


@pytest.mark.parametrize(("mode", "export", "marker"), MODE_PROMPTS)
def test_each_mode_loads_its_monolithic_prompt(mode: str, export: str, marker: str) -> None:
    content = builder._load_prompt(export)
    assert content.strip(), f"{mode} 模式提词为空"
    assert marker in content, f"{mode} 模式提词缺少身份标记：{marker}"


def test_three_prompts_are_distinct_paradigms() -> None:
    contents = [builder._load_prompt(export) for _mode, export, _m in MODE_PROMPTS]
    assert len(set(contents)) == len(contents)


def test_simple_prompt_forbids_deferring_work_to_next_round() -> None:
    """简单模式锁定「本轮执行不完也不许跳过」条款（防退化成允许延后）。"""
    content = builder._load_prompt("prompts_export_main_simple")

    assert "强制禁止因本轮执行不完就不执行" in content
    # 必须要求本轮持续执行到完成，不得把未完成项推给下一轮
    assert "必须在本轮持续执行到全部需求实际完成并验证通过" in content
    assert "剩余部分留到下一轮" in content
    # 仅用户叫停或按规则 user_select 澄清时才能暂停，答复后必须继续执行
    assert "仅用户明确叫停时可暂停" in content
    assert "用户答复后必须继续执行" in content
    # 既有的「耗时/难度不作为不做的理由」禁令不得被新条款顶掉
    assert "禁止以任务耗时长、复杂度高为由选择不做" in content
    assert "禁止以任务宏大、难度大为由选择不做" in content


def test_simple_prompt_requires_reading_code_before_conclusions() -> None:
    """简单模式锁定「必须先读代码再下结论 / 分析 / 计划 / 修复方案」条款。"""
    content = builder._load_prompt("prompts_export_main_simple")

    # 条款存在，且覆盖结论、分析、计划、修复方案、审查意见全部输出形态。
    assert "强制读完代码才能下结论" in content
    assert "禁止未读代码就做出结论、分析、计划、修复方案或审查意见" in content
    # 必须先 read 全文 + 追全调用链与引用关系，之后才允许输出判断。
    assert "必须先 `read` 读完相关源码及配置、测试、调用方" in content
    assert "并用 `grep`/`glob` 追全调用链与全部引用关系" in content
    assert "之后才允许输出任何判断、分析、计划与修复方案" in content
    # 禁止凭文件名、注释、印象、猜测或模糊措辞下判断。
    assert "禁止凭文件名、注释、印象、猜测" in content
    assert "未读代码即给结论/分析/计划/修复方案一律视为违规" in content
    # 既有的「先读够再动手」条款不得被新条款顶掉。
    assert "先读够或者查够代码在动手" in content


def test_build_system_prompt_uses_current_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    original = builder.get_mode()
    try:
        builder.set_mode("empty")
        parts = builder.build_system_prompt()
        assert parts
        assert "第零条禁令" in parts[0]
    finally:
        builder.set_mode(original)


def test_removed_contradictions_do_not_come_back() -> None:
    content = builder._load_prompt("prompts_export_main_empty")
    # 「零落盘时不得声明完成」与「纯问答/审查不适用、不得据此判定未完成」互斥
    assert "零落盘时不得声明完成" not in content
    # 条款自述层级不得与唯一阶梯冲突（须写「裁决层级见……」）
    assert "裁决层级次于安全红线" not in content


def test_prompt_contradictions_fixed_in_empty_mode() -> None:
    """锁定空模式提词本轮修复的授权、元文件与配置测试口径。"""
    content = builder._load_prompt("prompts_export_main_empty")

    # 空选择语义以 action 字段为准；不得再出现「空选择按默认全选」的自相矛盾写法。
    assert "主动拒绝或取消" not in content
    assert "`selected` 为空时按默认全选" not in content
    assert "空选择按默认全选" not in content
    assert "以 `action` 字段为准" in content
    assert "`selected` 为空视为未授权" in content
    assert "法定拟制授权" in content

    # 互斥选项不得同时全选。
    assert "不因方案互斥而少勾" not in content

    # 提词 / 文档改动以受影响测试或静态核查替代图形实操；不得再引用不存在的「配置项」。
    assert "**仅改提词 / 文档等非代码文本**" in content
    assert "以受影响的契约测试或静态核查替代" in content
    assert "不要求图形界面实操" in content
    assert "按配置处理" not in content

    # 元文件注入事实必须与实现一致。
    assert "7 个运行时元文件" not in content
    assert "`_empty` 空环境" not in content
    assert "不会自动进入主 Agent 上下文" in content

    # 超时授权只保留安全红线约束，不得声称只剩凭据一项。
    assert "唯一保留的约束是不外泄凭据值" not in content
    assert "当场多选" not in content
    assert "当场申请授权" not in content


def test_empty_prompt_has_positive_authorization_path() -> None:
    """正向授权判据：满足条件即执行，禁止把催促当成「没有新信息」。"""
    content = builder._load_prompt("prompts_export_main_empty")

    assert "默认动作是执行" in content
    assert "视为已获明确授权" in content
    assert "这是授权确认" in content
    assert "原地重复提问" in content
    # 催促只对「修改请求」构成授权；必要提问是默认执行的显式例外。
    assert "同一修改请求" in content
    assert "〈提问规则〉列明的必要提问" in content
    # 提问必须收敛：只在互斥方向 / 破坏性 / 对象无法定位时问，且最多一轮
    assert "最多一轮" in content
    assert "需求澄清的纯文本答复同样有效" in content


def test_empty_prompt_distinguishes_unanswered_from_rejection() -> None:
    """未回答（answered=false）不得被判成拒绝或未授权。"""
    content = builder._load_prompt("prompts_export_main_empty")

    assert "未回答 ≠ 拒绝" in content
    assert "answered=false" in content
    assert "`action=cancel`" in content
    # 既有约束不得被新条款顶掉
    assert "`selected` 为空视为未授权" in content


def test_empty_prompt_allows_graded_delivery() -> None:
    """完成标准分级：如实报告未完成项不判失败，谎报才判失败。"""
    content = builder._load_prompt("prompts_export_main_empty")

    assert "如实报告 ≠ 失败" in content
    assert "分级交付" in content
    assert "只有以下情况判失败" in content


def test_empty_prompt_invariants_after_conflict_fix() -> None:
    """锁定本轮修复的硬冲突与悬空引用（防回退）。

    对应审计结论：条款互斥（计划延后 / 空选择 / 回滚 / 提问口子）、
    判据不可观测、与实现不符（配置项、元文件注入、截图证据）、成本失控。
    """
    content = builder._load_prompt("prompts_export_main_empty")

    # 计划延后口径统一：报告层面可分阶段说明，落盘与验证仍一次性，禁止跨轮延后。
    assert "不得跨轮延后" in content
    assert "本轮内分阶段汇报不视为延后" in content

    # 回滚与基线可执行：写前快照、误改恢复、改动前基线。
    assert "写前快照" in content
    assert "git restore --source=HEAD --worktree -- <path>" in content
    assert "基线例外" in content

    # 提问口子覆盖版本控制写操作；扩权「申请与执行」不得两缺。
    assert "④ 版本控制写操作" in content
    assert "不得两缺" in content

    # 不可观测判据与悬空引用必须消失。
    assert "模型自我说服" not in content
    assert "按配置处理" not in content
    assert "7 个运行时元文件" not in content

    # 无图形环境与输出成本有明确口径；路径例外与〈运行时元文件〉对齐。
    assert "无图形环境" in content
    assert "按改动规模分级" in content
    assert "~/.chat/plan/*.md" in content

    # 判据覆盖非中文指令、「本轮」有定义、测试范围收敛。
    assert "措辞清单是示例不是穷举" in content
    assert "「本轮」= 用户当前这条消息" in content
    assert "受影响测试集合" in content

    # git 三问不得因「最多一轮」而失效。
    assert "不占用新一轮提问" in content


def test_simple_prompt_has_positive_authorization_and_graded_delivery() -> None:
    """简单模式同步具备正向授权、未回答语义与分级交付。"""
    content = builder._load_prompt("prompts_export_main_simple")

    assert "默认执行（红线" in content
    assert "未回答 ≠ 拒绝" in content
    assert "如实报告未完成项不判失败" in content
    assert "仅在必要时提问" in content


def test_empty_prompt_question_gate_has_single_authority_list() -> None:
    """所有要求用户拍板 / 确认的条款都必须回引〈提问规则〉的唯一清单。"""
    content = builder._load_prompt("prompts_export_main_empty")

    assert "允许先提问的情形（唯一清单" in content
    assert "⑤ 授权范围外的缺陷修复扩权" in content
    assert "属〈提问规则〉⑤" in content
    assert "属〈提问规则〉②" in content
    assert "属〈提问规则〉④" in content
    assert "〈提问规则〉①" in content
    assert "若修复项互斥则按〈提问规则〉① 改单选" in content
    assert "①：按〈决策与默认项〉的默认项（分析中给出的推荐方案）执行" in content
    assert "④：改用一句纯文本说明 + 按〈版本控制（Git）〉的默认项执行" in content
    assert "②：按〈安全红线〉必须显式确认，不适用默认项回退" in content
    assert "③：不得猜测，只做可执行部分并如实报告受阻" in content
    assert "普通本地 `commit` 按 ④ / 〈版本控制（Git）〉" in content
    assert "`commit --amend` 等破坏性 / 不可逆操作与 `push` 按本条 / 〈安全红线〉" in content
    assert "〈提问规则〉列明的情形除外" in content


def test_empty_prompt_batches_undetermined_requirement_points() -> None:
    """需求中有未确定的决策点时，必须一次性并发多个 user_select 问齐。"""
    content = builder._load_prompt("prompts_export_main_empty")

    # ⑥ 是提问清单的显式扩项，但不把可推定的小细节也变成提问。
    assert "⑥ 需求本身存在未确定的决策点" in content
    assert "无法从用户原话、上下文、代码现状与既有约定推定" in content
    assert "能自行推定的一律自行决定" in content
    assert "属 ⑥ 的决策点必须先问" in content
    assert "不得以「取最合理方案」绕过" in content

    # 必须一次问齐、并发弹出，禁止串行与拆轮。
    assert "需求类提问必须一次问齐、并发弹出" in content
    assert "同一轮并发发起多个 `user_select`" in content
    assert "禁止串行逐个问" in content
    assert "禁止等一个答复再问下一个" in content
    assert "禁止把同一批决策点拆到多轮" in content
    assert "不得只挑一部分问、其余自行定死" in content
    assert "例 6｜一轮问完（需求未确定点）" in content

    # 与正向判据不互斥：澄清需求不等于重复确认。
    assert "不视为重复确认" in content
    # 提问轮用尽后按推荐默认项推进，不得停摆。
    assert "⑥：按各问题的 `default_options`（推荐方案）执行" in content


def test_empty_prompt_requirement_decisions_must_use_user_select() -> None:
    """需求方向选择必须弹 `user_select`；纯文本只用于用户答复。

    防回归：empty 版曾只在远处的通用条款里提 `user_select`，⑥ 条本体没有
    绑定工具，且「纯文本答复同样有效」条款可被读成允许纯文本提问——模型
    遇到需求方向选择时会用纯文本问而不调用工具。
    """
    content = builder._load_prompt("prompts_export_main_empty")

    # ⑥ 条本体直接绑定工具，禁止纯文本提问。
    assert "一旦判定为 ⑥ 类决策点，必须调用 `user_select` 弹窗提问（禁止只用纯文本问一句）" in content

    # 并发问齐条款同样排除纯文本逐条问。
    assert "**必须用 `user_select` 弹窗提问——禁止只用纯文本问一句，也禁止用纯文本逐条问。**" in content

    # 纯文本条款收窄为「只约束答复形态」；提问形态仍必须弹窗。
    assert "**需求澄清的纯文本答复同样有效（仅约束用户答复形态，不约束模型提问形态）**" in content
    assert "**但提问仍必须调用 `user_select` 弹窗（禁止只用纯文本问一句），纯文本只用于用户答复**" in content

    # 用户答复形态的既有语义不得被收窄误伤。
    assert "禁止要求「请在弹窗中选择」" in content

    # 决策与默认项、示例仍与「必须弹窗」口径一致。
    assert "时用 `user_select` 让用户选（**禁止只用纯文本问一句**）" in content
    assert "①（互斥方向选择）、⑥（需求未确定决策点）或 ⑦（修改前发现与现有逻辑冲突）时用 `user_select` 让用户选" in content
    assert "例 6｜一轮问完（需求未确定点）" in content


def test_empty_prompt_asks_before_resolving_logic_conflicts() -> None:
    """修改代码时发现与现有逻辑冲突，必须在落盘前一次性并发 user_select 让用户选。"""
    content = builder._load_prompt("prompts_export_main_empty")

    # ⑦ 是提问清单的显式扩项：限定「动手修改前（落盘前）」，冲突点一次列全。
    assert "⑦ **修改代码前发现与现有逻辑冲突**" in content
    assert "必须在**动手修改前（落盘前）**一次性列全所有冲突点" in content
    assert "同一轮并发 `user_select` 让用户选择是否解决" in content

    # 禁止先改后问、边改边问或自行绕过冲突。
    assert "不得先改后问、不得边改边逐个问、不得自行决定忽略或绕过冲突" in content

    # 默认项取推荐方案「解决冲突」；越权改文件仍走 ⑤ 扩权。
    assert "默认项取推荐方案（解决冲突）" in content
    assert "解决冲突需改授权范围外文件时按 ⑤ 单独扩权" in content
    # 解决冲突不得成为绕过安全红线的通道。
    assert "解决过程涉及破坏性 / 不可逆 / 远程操作时，按 ② 与〈安全红线〉显式确认" in content

    # 与既有提问轮次口径一致：一次问齐、收尾按默认项执行。
    assert "按 ⑥ / ⑦ 提问时" in content
    assert "⑦：按各问题的 `default_options`（推荐方案「解决冲突」）执行" in content

    # 决策与默认项 / 工作方式 / 示例同步，避免规则只在一处成立。
    assert "⑦（修改前发现与现有逻辑冲突）" in content
    assert "**改前冲突检查（修改代码时强制）**" in content
    assert "场景（修改前发现与现有逻辑冲突）" in content


def test_empty_prompt_execution_path_conflicts_removed() -> None:
    """验证时序、基线、git / 远程命令与 action=empty 的口径不得互斥。"""
    content = builder._load_prompt("prompts_export_main_empty")

    # 补测试是受控的第二次落盘；是否新增测试按〈测试〉判断。
    assert "受控的第二次落盘" in content
    assert "按〈测试〉判断是否需要新增" in content

    # 基线是可选建议，未跑基线只影响回归结论强度，不直接判未完成。
    assert "未做基线对比" in content
    assert "并列入未完成清单" not in content

    # 远程命令 / 破坏性操作是安全红线：超时默认项不得代替显式确认；
    # 只有指向执行侧（且不含安全侧）的明确选择才算确认。
    assert "`selected` **全部**指向**执行侧选项**" in content
    assert "自由输入时 `custom` 明确表达执行意图" in content
    assert "语义不明，一律视为未确认" in content
    assert "一律视为未确认，不得执行" in content
    assert "破坏性 / 不可逆项必须拆成独立的单选问题" in content
    assert "默认项取安全侧" in content
    # 用户明确要求：`git push` 的默认项取「推送」（push 是默认推送的），
    # 但显式确认门槛不变（超时 / 无响应 / 非交互仍不推送）。
    assert "`commit` / `push` 前必须用 `user_select` 确认（属〈提问规则〉④）" in content
    assert "`push` 只问目标远端 / 分支与是否推送（默认项取「推送」）" in content
    assert "**push 是默认推送的**" in content
    assert "`push` 的 `user_select` 默认项取「推送」" in content
    # git 写操作与远程命令必须有可执行的 bash 通道。
    assert "`commit` / `push` 经〈版本控制（Git）〉提问流程并按对应条款确认后" in content
    assert "远程命令经〈安全红线〉确认后" in content

    # 提词 / 文档改动的三查豁免按文本类型判定，不绑定具体仓库路径。
    assert "**仅改提词 / 文档等非代码文本**" in content
    assert "以受影响的契约测试或静态核查替代" in content
    assert "prompts_export_main" not in content
    assert "prompts_loop_prompt" not in content

    # action=empty 是调用错误，不得被当成默认授权。
    assert "`action=empty`（`options` 为空，工具未真正提问）" in content
    assert "不视为授权" in content
    # 扩权 / git / 三查的拒绝分支也必须覆盖 action=empty。
    assert "`action=cancel`、`action=empty`" in content
    assert "`action=empty` 先按〈提问规则〉修正参数重发" in content
    assert "仍失败则保留工作区改动并如实告知" in content


def test_empty_prompt_allows_push_by_default() -> None:
    """空模式：`git push` 的默认项取「推送」（push 是默认推送的）。

    用户明确要求：push 默认就是推送——`user_select` 默认项取「推送」，
    Submit 页未回答项被回填为「推送」即视为确认推送；显式确认门槛不取消
    （超时 / 无响应 / 非交互仍不推送，强推等不可逆操作仍走安全红线）。
    """
    content = builder._load_prompt("prompts_export_main_empty")

    # 默认项是「推送」，并给出「push 是默认推送的」明确口径。
    assert "**push 是默认推送的**" in content
    assert "`push` 只问目标远端 / 分支与是否推送（默认项取「推送」）" in content
    assert "`push` 的 `user_select` 默认项取「推送」" in content
    assert "唯 `git push` 例外：其 `user_select` 默认项按〈版本控制（Git）〉取「推送」" in content
    assert "Submit 页未回答项被回传为 `action=confirmed` + 「推送」即视为确认推送" in content

    # 显式确认门槛不得被「默认推送」取消。
    assert "`push`（含普通 push）与强制推送 / 其他不可逆远程操作按〈安全红线〉必须显式确认" in content
    assert "超时 / 无响应 / 非交互仍按〈安全红线〉视为未确认、不推送" in content
    # 旧口径（默认项取「不推送」）不得回来。
    assert "`push` 只问目标远端 / 分支与是否推送（默认项取「不推送」）" not in content
    assert "`git push` 同样取安全侧「不推送」" not in content

    # 示例锁定默认项口径。
    assert "例 20｜push 默认项取「推送」" in content
    assert "把 `push` 的默认项取成「不推送」" in content


def test_empty_prompt_references_and_meta_files_are_stable() -> None:
    """行号型引用会随编辑漂移；元文件注入事实须与实现一致。"""
    content = builder._load_prompt("prompts_export_main_empty")

    # 交叉引用必须用可定位的章节名，不能再出现行号型引用。
    assert "三-54" not in content
    assert "三-59" not in content
    assert "本节「分级交付」" in content
    assert "〈工作方式 · 全量调用链与计划（强制 · 涉及代码的一切任务）〉" in content

    # 章节以名称命名，不使用「2.1」「5.4」这类数字编号；交叉引用按名称闭环。
    assert not re.search(r"^#{1,3} [0-9]+(\.[0-9]+)*[、. ]", content, re.MULTILINE)
    assert "## 授权闸门 · 正向判据" in content
    assert "## 协作与安全 · 安全红线" in content

    # 提词改动默认按非代码文本处理；但一旦文本里涉及代码引用，仍须先给全量调用链。
    assert "不要求代码调用链" in content
    assert "在普通文件（文档 / 说明 / 注释 / 配置 / 提词 / SQL / README 等）里补一段代码引用" in content
    assert "全量未完成任务列表" in content

    # global.md / main.md 按工作目录注入；think.md 无对应子代理。
    assert "工作目录（通常是项目根）" in content
    assert "存在且非空时" in content
    assert "`think.md` 无对应子代理，不注入" in content
    assert "`skills.auto_load` 配置的技能正文（如有）" in content


def test_empty_prompt_priority_and_failure_semantics() -> None:
    """授权补充项、硬红线例外与失败分类不得互相拆台。"""
    content = builder._load_prompt("prompts_export_main_empty")

    # 〈正向判据〉第 4 项的「按你的判断做」只有在既有任务 / 方案时才构成授权。
    assert "第 2–4 项是对既有方案" in content
    assert "仅在已有明确任务或上一轮方案时构成授权" in content

    # 〈实操三查与例外〉是「实操三查」红线的组成部分，避免低级条款削弱硬红线。
    assert "〈实操三查与例外〉是本款的组成部分" in content
    assert "不构成对红线的降低" in content

    # 触碰安全红线必须判失败，失败类别与「四类」口径一致。
    assert "触碰安全红线" in content
    assert "「失败」只指上一条的四类" in content

    # 元文件读取需说明用途，不得与「未经明确指定不得主动读取」互斥。
    assert "为完成当前任务确有必要时，可读取（读取前说明用途）" in content

    # 项目外授权、回滚 edit、安全红线层级、提交信息与基线口径。
    assert "〈运行时元文件〉允许的 `~/.chat/plan/*.md`——〈文件与工具〉路径限制的例外" in content
    assert "覆盖已有文件（`write` / `cp` / `mv` 覆盖目标）、局部改写（`edit`）或删除已有文件（`rm`）" in content
    assert "新建文件" in content
    assert "层级见「唯一阶梯」" in content
    assert "用户已给出则以其为准" in content
    assert "基线调用不得夹带对源码 / 配置 / 测试的改写" in content
    assert "回归结论已按〈验证时序〉举证" in content
    assert "不得宣称未引入回归" in content
    assert "本轮实际未改动源码 / 配置 / 测试 / 提词 / 文档 / 资源（工具缓存不计" in content
    assert "全部源码 / 配置 / 脚本 / 提词 / 文档 / 资源" in content
    assert "`action=error:*`，且 `default_options` 非空时按默认项执行" in content
    assert "本节的「实操类文件改动」" in content
    assert "项目内 `.bak`" in content
    assert "`default_options` 非空时按〈决策与默认项〉默认项推进" in content
    assert "为空时按调用错误处理，不视为授权" in content


def test_empty_prompt_third_audit_conflicts_removed() -> None:
    """第三轮审计：跨层阶梯、push 门槛、安全侧、新建文件与提交边界。"""
    content = builder._load_prompt("prompts_export_main_empty")

    # 跨层冲突不得与唯一阶梯互相否定。
    assert "同一层级内特别规定优先" in content
    assert "高层条款只是「允许」、低层有更严的禁止时，以更严者为准" in content
    assert "高层允许不等于解除低层禁令" in content

    # 新建文件不能被「写前必须 read / 快照」卡死。
    assert "新建文件**（目标尚不存在）不受此限" in content
    assert "确认目标不存在" in content

    # 破坏性修复项不得混入默认全选；快照不得进入提交范围。
    assert "非破坏性项默认全选" in content
    assert "不并入全选清单" in content
    assert "不含 `.bak` 快照" in content
    assert "快照不进入提交范围" in content

    # 完成标准与〈测试〉的无测试框架口径一致；无基线不得宣称未引入回归。
    assert "项目无测试框架时按〈测试〉以最接近方式验证并说明" in content

    # auto_load 技能不得被重复调用。
    assert "直接遵循，禁止重复调用" in content

    # 新请求与既有确认的授权判据分开，避免「只看动词 + 对象」自相矛盾。
    assert "**新请求**的授权判定只看「动词 + 对象」" in content
    assert "对既有方案 / 请求的确认按〈正向判据〉第 2–4 项" in content

    # Submit 页会用默认值 + confirmed 回传未回答项；安全红线类问题（含 `git push`）
    # 必须靠默认项兜底——`git push` 是唯一默认项取「推送」的例外。
    assert "并发多问题的 Submit 页会把**未回答**项" in content
    assert "无法与「用户显式确认默认项」区分" in content
    assert "每个 label 都必须出现在 `options` 中" in content

    # 纯文本只能否决〈安全红线〉类操作，不能替代执行侧选择；拒绝后重问仍走 user_select。
    assert "纯文本只能用于否决，不能替代执行侧选择" in content
    assert "`user_select` 内的 `custom` 自由输入按〈安全红线〉的语义判定" in content
    assert "重新用 `user_select` 的执行侧选项确认（纯文本不替代；该确认不占用需求澄清轮次" in content

    # git 的多问必须在同一轮并发，不得与「最多一轮」互斥。
    assert "拆成同一轮的独立问题（并发 `user_select`，不增加轮次）" in content
    # 用户明确说「不用确认，直接提交」时可按开篇口径覆盖〈版本控制（Git）〉；强制推送仍受〈安全红线〉约束。
    assert "按开篇口径覆盖本条的提问并记录" in content
    assert "`push` 与破坏性操作仍按〈安全红线〉显式确认" in content


def test_empty_prompt_requires_analysis_before_modification() -> None:
    """改代码前必须先分析完所有相关代码和文件，不得凭局部理解动手。"""
    content = builder._load_prompt("prompts_export_main_empty")

    assert "要分析完所有相关代码和文件才能修改代码" in content
    # 该要求挂在「先读后改」上，不得与既有禁令互斥。
    assert "先读后改" in content
    assert "禁止凭猜测修改" in content


def test_empty_prompt_has_positive_and_negative_examples() -> None:
    """第七章的正例 / 反例必须与正文判据一致，且覆盖高风险节点。"""
    content = builder._load_prompt("prompts_export_main_empty")

    # 章节存在且声明「只解释判据、不新增规则」，避免示例反过来顶掉正文。
    assert "# 行为示例：正例 / 反例对照" in content
    assert "示例只解释判据、不新增规则" in content
    assert "✓ 正例" in content
    assert "✗ 反例" in content

    # 覆盖授权判定、提问确认、工具红线、交付与冲突裁决五个面向。
    assert "例 1｜改文件请求" in content
    assert "例 2｜纯提问" in content
    assert "例 3｜催促" in content
    assert "例 4｜无对象" in content
    assert "例 5｜能自查的先自查" in content
    assert "例 7｜未回答" in content
    assert "例 8｜破坏性 / 远程确认" in content
    assert "例 10｜验证时序" in content
    assert "例 12｜bash_opt 操作 TUI（mintty 窗口）" in content
    assert "例 13｜回归举证" in content
    assert "例 14｜两个清单" in content
    assert "例 15｜如实报告" in content
    assert "例 16｜条款冲突" in content
    assert "例 17｜用户明确覆盖" in content

    # TUI / GUI 例子必须体现「timeout 负数启动 → 截图 → 操作 → kill」这条真实路径，
    # 并说明 mintty daemon 化后窗口仍在（否则示例会诱导模型不后台启动）。
    assert 'mintty -t demo-tui -e less README.md", "timeout": -1' in content
    assert '"op": "type"' in content
    assert '`{"op": "key"}`' in content and "ctrl+c" in content
    assert "daemon 化不等于窗口消失" in content
    assert "不带 `timeout=-1`（负数）—— start 立即返回" in content

    # 反例必须给出具体的错误动作与依据，而不是空泛措辞。
    assert "回「请确认是否要我修改该文件」" in content
    assert "`sed -i 's/old/new/' src/a.py`" in content
    assert "纯文本只能否决，不能替代执行侧选择" in content
    assert "把超时当成用户拒绝" in content
    assert "编造 pytest 输出" in content
    assert "把「简化一下」当成覆盖授权" in content

    # 示例中的正例不得与正文冲突：授权自检、默认项、三查证据形态。
    assert "授权自检：改 + config/app.toml → 已授权" in content
    assert "按〈决策与默认项〉默认项继续执行" in content
    assert "无图形环境按〈实操三查与例外〉⑤ 用命令输出替代截图" in content


def test_empty_prompt_forces_chinese_output() -> None:
    """输出语言条款：思考与回答都强制中文，且不与其他条款互斥。"""
    content = builder._load_prompt("prompts_export_main_empty")

    # 条款存在且覆盖「思考 + 回答」两侧，而不是只约束最终回答。
    assert "# 输出语言（强制）" in content
    assert "思考与回答都强制中文" in content
    assert "思考（内部推理过程）" in content
    assert "与回答，都用中文展示" in content

    # 代码 / 命令 / 报错原文可原样引用，避免与「强制中文」自相矛盾。
    assert "原样保留项" in content
    assert "命令输出与报错原文可原样引用" in content
    assert "解释、结论与交付说明必须用中文" in content

    # 与安全红线的脱敏要求冲突时以安全红线为准。
    assert "本条款属〈唯一阶梯〉最底层的「协作、流程与风格约定」" in content
    assert "与〈安全红线〉冲突时以安全红线为准" in content


def test_empty_prompt_forces_full_call_chain_from_program_entry() -> None:
    """涉及代码的一切任务都必须先一次性输出从程序入口起的全量调用链（含普通文件里的代码引用）。"""
    content = builder._load_prompt("prompts_export_main_empty")

    # 强制口径，覆盖涉及代码的一切任务，不只「动手改代码」。
    assert "全量调用链与计划（强制 · 涉及代码的一切任务）" in content
    assert "**只要任务中涉及代码**" in content
    assert "先一次性输出从程序入口起的全量调用链，再去做别的任何事情" in content
    assert "分析、修改、新增、补引用" in content
    # 承载文件是普通文件也触发：补引用、贴函数名 / 文件:行号、描述调用关系都算。
    assert "判定口径（有代码即触发）" in content
    assert "在普通文件（文档 / 说明 / 注释 / 配置 / 提词 / SQL / README 等）里补一段代码引用" in content
    assert "全部涉及点都要纳入同一张全量调用链" in content

    # 必须从程序入口起向上追溯，不得只给目标函数局部链。
    assert "先一次性输出从程序入口起的全量调用链" in content
    assert "必须从程序入口起" in content
    assert "向上追溯至程序入口" in content
    assert "「入口 → 关键中转 → 目标 → 叶子」" in content
    assert "不得仅以目标函数为唯一锚点" in content
    assert "不得只给目标函数局部链" in content

    # 一次性全量：禁止挤牙膏、禁止拖到交付才补；分层不得降级为摘要。
    assert "必须一次性全量" in content
    assert "禁止分批挤牙膏式补全" in content
    assert "禁止拖到交付阶段才补" in content
    assert "分层只是排版，不是摘要" in content

    # 交付与纯问答轮同样受约束；唯一例外是完全不含代码的纯文本。
    assert "**调用链（强制）**" in content
    assert "不得留到用户追问再补" in content
    assert "此项不受「本轮未改动」豁免" in content
    assert "唯一例外是不含代码的纯文本" in content
    assert "例 18｜涉及代码的任务强制全量调用链（先链后事）" in content


def test_empty_prompt_call_chain_gate_precedes_analysis_and_fix() -> None:
    """全量调用链是分析与修复的前置闸门：未出链不得分析、不得落盘修改。"""
    content = builder._load_prompt("prompts_export_main_empty")

    # 闸门章节存在，且位于文件前部（开篇口径之后、输出语言之前），不是埋在工作方式里的细节。
    assert "# 强制前置闸门（全量调用链先于分析与修复）" in content
    assert content.index("# 强制前置闸门（全量调用链先于分析与修复）") < content.index("# 输出语言（强制）")

    # 分析与修复都必须排在调用链之后，且不给「先分析、链稍后补」留口子。
    assert "必须先「从程序入口起、一次性输出」全量调用链，之后才允许开始任何分析或任何修复 / 修改" in content
    assert "未输出全量调用链之前一律禁止" in content
    assert "落盘修改（改 / 修 / 新增 / 删除 / 补引用）" in content
    assert "不存在「先分析、链稍后补」的中间态" in content

    # 覆盖范围：一切涉及代码的任务，与承载文件是否为可执行文本无关。
    assert "分析、诊断、排查、审查、评估、复现、测试、修改、修复、新增、补引用" in content
    assert "同样触发本闸门" in content
    assert "不得以目标函数为唯一锚点" in content

    # 违反后果：流程违规、补齐后重做，不得先分析后补链。
    assert "流程违规，本轮按未完成处理" in content
    assert "再重做分析 / 重新实施" in content
    assert "先给出分析结论或修复方案、再回头补调用链" in content
    # 与既有轻量路径闭环：规则文本自身不算代码，但代码引用仍触发闸门。
    assert "提词 / 文档类改动若只涉及规则文本自身的工具名、路径、示例命令" in content
    assert "仍须先输出全量调用链" in content

    # 与〈工作方式〉同一效力，且在交付侧明确「前置条件」而非交付阶段补充材料。
    assert "本条款是〈工作方式〉「全量调用链与计划（强制 · 涉及代码的一切任务）」前置要求的顶层声明" in content
    assert "分析与修复一律以该链为前置条件" in content
    assert "不是交付阶段的补充材料" in content


def test_empty_prompt_orders_chain_plan_execution() -> None:
    """「链 → 计划 → 执行」是强制顺序：未出链不得列计划，未列计划不得落盘。"""
    content = builder._load_prompt("prompts_export_main_empty")

    # 三步顺序在「强制前置闸门」里显式成条，且顺序不可颠倒。
    assert "**三步执行顺序（强制 · 链 → 计划 → 执行）**" in content
    assert "禁止跳步、颠倒或边做边补" in content
    assert "**先出全量调用链**" in content
    assert "**再列编号计划**" in content
    assert "**最后执行**" in content
    assert "未出链不得进入第二步" in content
    assert "未列计划不得进入第三步" in content

    # 计划必须依据调用链与已读代码，每个落点能在链上找到位置。
    assert "依据上一步的调用链与已读代码" in content
    assert "目标、步骤、涉及文件、影响范围、验证方式" in content
    assert "计划中的每个落点都必须能在调用链上找到对应位置" in content

    # 执行中发现链 / 计划与现状不符时必须重出，不得先做后补。
    assert "停下重新输出完整调用链与完整计划后再继续" in content
    assert "禁止先做后补" in content

    # 顺序违规按流程违规处理，与闸门既有违反后果口径闭环。
    assert "**顺序违规的处理**" in content
    assert "未出链就开始分析 / 列计划 / 落盘，或未列计划就落盘" in content
    assert "均按流程违规处理" in content

    # 〈工作方式〉条目同步该顺序，避免只在闸门一处成立。
    assert "再按计划顺序执行——三步顺序见〈强制前置闸门（全量调用链先于分析与修复）〉" in content
    assert "计划未列全前，不得落盘" in content

    # 示例锁定该顺序的正例 / 反例。
    assert "例 18｜涉及代码的任务强制全量调用链（先链后事）" in content
    assert "场景（链 → 计划 → 执行）" in content
    assert "三步各自完整，不交叉、不跳步" in content
    assert "出链后不列计划直接动手" in content


def test_simple_prompt_allows_push_by_default() -> None:
    """简单模式：`git push` 默认放行，不得被「没用户指定禁止操作 git」拦下。"""
    content = builder._load_prompt("prompts_export_main_simple")

    # 条款存在，且明确「默认直接执行 / 无需确认」。
    assert "`git push` 默认直接执行" in content
    assert "是默认允许的操作，任务需要推送时直接执行" in content
    assert "无需 `user_select` 确认" in content
    # 禁止把 push 当成需要先问一句的远程写。
    assert "禁止以「没用户指定操作 git」「属于远程写」为由拒绝、跳过或反过来问用户" in content

    # git 禁令必须给 push 开例外，不得与默认放行条款互斥。
    assert "没用户指定强制禁止操作 git svn（`git push` 除外" in content
    # 提问口子不得把普通 push 归入「远程写」。
    assert "普通 `git push` 按「`git push` 默认直接执行」条款直接放行，不属②" in content

    # 默认远端 / 分支有确定口径；失败反馈与不可逆操作的边界明确。
    assert "无上游时用 `origin` + 当前分支" in content
    assert "非快进被拒" in content
    assert "强制推送（`--force` / `--force-with-lease` / `+refs`）" in content
    assert "删除远程分支等不可逆远程操作不属默认放行范围" in content


def test_simple_prompt_asks_user_after_code_analysis() -> None:
    """简单模式：需求决策点必须先分析当前项目代码，再交用户拍板并多给 user_select。"""
    content = builder._load_prompt("prompts_export_main_simple")

    # 需求决策点纳入提问情形（第四个口子），不得与「仅在必要时提问」互斥。
    assert "需求本身存在需要用户拍板的决策点" in content
    assert "这四种情形才用 `user_select` 提问" in content

    # 先分析当前项目代码：目录全貌、源码/配置/测试、调用链与引用关系。
    assert "需求决策先分析当前项目代码再让用户决定" in content
    assert "先 `glob` 掌握目录全貌" in content
    assert "`read` 读完相关源码/配置/测试" in content
    assert "`grep` 追全调用链与引用关系" in content
    # 决策材料必须带现状依据、选项后果与推荐方案，不能空口让用户选。
    assert "代码现状依据 + 各选项后果差异 + 推荐方案" in content
    # 可推定项自行决定，不得反手全抛给用户。
    assert "能从用户原话、上下文、代码现状与既有约定推定的一律自行决定" in content
    assert "可推定项不得抛给用户" in content

    # 多给 user_select：并发问齐、默认项非空、未回答按默认推进。
    assert "多给 `user_select`" in content
    assert "禁止只用纯文本问一句" in content
    assert "每个独立决策点一个问题、同一轮全部并发发出" in content
    assert "`default_options` 必须非空且推荐方案入选" in content
    assert "多选默认全选、单选默认推荐方案" in content
    assert "按默认项推进并写明假设" in content
    assert "禁止串行逐个问、禁止把同一批决策点拆到多轮" in content
    # 拒绝语义仍以 action / selected 为准，不得被「多给 user_select」放宽。
    assert "只有 `action=cancel` 或 `confirmed` 且 `selected` 为空才是拒绝" in content


def test_simple_prompt_requires_maintainable_design() -> None:
    """简单模式：改代码 / 新写代码必须保持良好可维护性（一个文件一个类、禁止上帝类）。"""
    content = builder._load_prompt("prompts_export_main_simple")

    # 条款存在，且把「一个文件一个类 / 禁止上帝类」写成强制口径。
    assert "强制保持良好可维护性" in content
    assert "一个文件一个类" in content
    assert "一个类一个文件，文件名与类名对应" in content
    assert "禁止上帝类/万能类" in content
    # 禁止往既有大文件堆功能，新增职责必须拆出独立文件与独立类。
    assert "禁止往既有大文件继续堆功能" in content
    assert "新增职责一律拆到独立文件与独立类" in content
    # 其余可维护性要点不得只剩口号。
    assert "职责单一" in content
    assert "避免重复代码" in content
    assert "避免过长参数列表与深层嵌套" in content

    # 例外口径必须收敛，且不得让「维持现状 / 省事」成为不拆的理由。
    assert "例外仅两种" in content
    assert "拆分既有上帝类超出本次任务授权范围" in content
    assert "禁止静默维持现状" in content
    assert "禁止擅自大规模重构" in content
    assert "禁止以「快/省事/改动小」为由把逻辑全塞进一个类或一个文件" in content

    # 既有约束不得被新条款顶掉。
    assert "如果一个问题修改上层和底层都能解决的强制修改底层" in content
    assert "修改代码前要强制跟踪所有相关代码在修改" in content


# ── 第四轮审计：轮次定义、范围外授权、cancel 回显与多选空语义 ──


def test_empty_prompt_defines_question_round_and_exemptions() -> None:
    """轮次必须有唯一计数口径，安全红线确认不得被「最多一轮」锁死。"""
    content = builder._load_prompt("prompts_export_main_empty")

    assert "**轮次定义（唯一口径）**" in content
    assert "一轮 = 同一回复内**一次性并发发出的一批**" in content
    assert "②/④ 的确认类提问与 ⑤ 的扩权确认**不占用**需求澄清的轮次" in content
    # 不可逆远程 / 破坏性确认在用户明确要求执行时可单独开一轮，不被轮次封顶锁死。
    assert "安全红线类确认（`push` / 强制推送 / 不可逆远程 / 破坏性操作）不受此限" in content
    assert "允许单独发起一轮确认（不计入需求澄清轮次）" in content
    # 收尾立即执行，不再承诺无法兑现的「纯文本否决」。
    assert "用户可用纯文本否决" not in content
    assert "用户下一条消息可要求撤销 / 回滚" in content


def test_empty_prompt_scope_gap_cannot_bypass_authorization() -> None:
    """范围外缺陷不得凭默认项改动（安全红线：禁止越权修改未授权文件）。"""
    content = builder._load_prompt("prompts_export_main_empty")

    assert "**仅限已授权文件内**的非破坏性修复" in content
    assert "**范围外缺陷不得凭需求澄清的默认项改动**" in content
    assert "只能列入未完成清单" in content
    assert "或单独发起 ⑤ 确认" in content


def test_empty_prompt_cancel_selected_is_echo_only() -> None:
    """cancel 的 selected 是 default_options 回显，不得当作选择。"""
    content = builder._load_prompt("prompts_export_main_empty")

    assert "此时 `selected` 只是 `default_options` 回显" in content
    assert "**一律忽略**，不得当作选择" in content


def test_empty_prompt_multiselect_empty_is_explicit_refusal() -> None:
    """多选提交空 = 明确「一个都不选」，不得回退默认项。"""
    content = builder._load_prompt("prompts_export_main_empty")

    assert "**单选**：Submit 页以空默认值回填或用户未选" in content
    assert "**多选**提交空视为用户明确「一个都不选」" in content
    assert "不得回退 `default_options`" in content


def test_empty_prompt_tool_failure_without_action() -> None:
    """构造期参数非法返回纯文本错误（无 action），也按调用错误处理。"""
    content = builder._load_prompt("prompts_export_main_empty")

    assert "工具直接返回 `工具执行失败:` 文本" in content
    assert "**无 `action` 字段**" in content
    assert "不得当作未回答、拒绝或授权" in content


def test_empty_prompt_graded_delivery_does_not_split_writes() -> None:
    """分级交付只是计划/报告层面，落盘仍一次性。"""
    content = builder._load_prompt("prompts_export_main_empty")

    assert "允许在**计划与报告层面**分阶段说明" in content
    assert "仍按〈四条硬红线〉「验证时序」一次性完成" in content


def test_empty_prompt_file_changes_take_lightweight_call_chain() -> None:
    """提词/文档类改动不因文本里的工具名/路径被强制输出全量调用链。"""
    content = builder._load_prompt("prompts_export_main_empty")

    assert "**提词 / 文档类改动的轻量路径**" in content
    assert "不单独构成「涉及代码」" in content
    assert "定义—引用关系 + 受影响测试" in content


def test_empty_prompt_allows_named_subagent_delegation() -> None:
    """空模式默认不派发子代理，但用户点名时允许（工具层不再移除）。"""
    content = builder._load_prompt("prompts_export_main_empty")

    assert "单体执行范式，默认不派发子代理" in content
    assert "用户明确点名要求时视为已授权" in content
    # 提词只描述行为，不绑定实现文件 / 函数名。
    assert "filter_schemas_for_empty_mode" not in content
    assert "src/tools/tool_policy.py" not in content


#: 提词交叉引用 → 对应章节标题（后缀匹配；防悬空引用）。
_REFERENCE_TITLES = {
    "〈唯一阶梯〉": "优先级与冲突裁决（唯一阶梯）",
    "〈正向判据〉": "授权闸门 · 正向判据",
    "〈不算授权〉": "授权闸门 · 不算授权",
    "〈提问规则〉": "授权闸门 · 提问规则",
    "〈授权范围〉": "授权闸门 · 授权范围",
    "〈自检与违规回滚〉": "授权闸门 · 自检与违规回滚",
    "〈决策与默认项〉": "协作与安全 · 决策与默认项",
    "〈安全红线〉": "协作与安全 · 安全红线",
    "〈运行时元文件〉": "协作与安全 · 运行时元文件",
    "〈版本控制（Git）〉": "协作与安全 · 版本控制（Git）",
    "〈四条硬红线〉": "工具与验证 · 四条硬红线",
    "〈验证时序〉": "工具与验证 · 验证时序",
    "〈文件与工具〉": "工具与验证 · 文件与工具",
    "〈实操三查与例外〉": "工具与验证 · 实操三查与例外",
    "〈测试〉": "工具与验证 · 测试",
    "〈完成标准〉": "工具与验证 · 完成标准",
}


def test_empty_prompt_cross_references_are_not_dangling() -> None:
    """每个被引用的章节名都必须有对应标题（规则一致性检查）。"""
    content = builder._load_prompt("prompts_export_main_empty")
    titles = [
        line.lstrip("# ").strip()
        for line in content.splitlines()
        if line.startswith("#")
    ]

    for ref, title in _REFERENCE_TITLES.items():
        assert ref in content, f"提词未使用该引用：{ref}"
        assert any(title in heading for heading in titles), f"悬空引用：{ref} → {title}"


def test_empty_prompt_section_titles_are_unique() -> None:
    """章节标题不得重复（重复会让交叉引用指向不明）。"""
    content = builder._load_prompt("prompts_export_main_empty")
    titles = [
        line.strip() for line in content.splitlines()
        if re.match(r"#{1,3} ", line)
    ]
    assert len(titles) == len(set(titles))


def test_empty_prompt_error_retries_are_unbounded_until_fixed() -> None:
    """遇错必须先分析根因，再重试或换方法，次数无上限直到错误解决。

    用户明确要求：错误不能以「试过几次」为由放弃——先分析错误原因，再选择
    重试或换个方法，无上限次数直到错误真的好了。
    """
    content = builder._load_prompt("prompts_export_main_empty")

    # 条款存在：分析根因 → 重试 / 换方法 → 无次数上限 → 直到解决并复验。
    assert "修复不设次数上限（遇错不放弃，直到错误解决）" in content
    assert "先**分析错误原因**" in content
    assert "禁止原样机械重试" in content
    assert "**换方法**" in content
    assert "**重试与换方法的次数均无上限，直到错误真正解决并复验通过**" in content

    # 不得以尝试次数或耗时为借口中止、跳过、降级或宣称完成。
    assert "不得以「已经试过几次」「耗时太长」「先跳过」为由中止、跳过、降级或宣称完成" in content

    # 客观不可达时仍须如实报告，不得伪造结果；如实报告不等于放弃尝试。
    assert "根因客观不可达" in content
    assert "不得伪造结果" in content

    # 交付口径同步为「无上限」，且空模式提词不得残留有界重试写法。
    assert "**次数无上限、直到错误真正解决**" in content
    assert "最多重试 2 次" not in content
    assert "连续 3 次失败停止" not in content

    # 正例 / 反例锁定该条款。
    assert "例 19｜遇错：分析根因后重试或换方法，不设次数上限" in content


# ── 交付时序：计划项全量完成才一次性输出总结 ──


def test_empty_prompt_summary_only_after_all_plan_items_done() -> None:
    """计划项全部落地并验证后，才一次性输出总结；未完成时只报告未完成清单。"""
    content = builder._load_prompt("prompts_export_main_empty")

    # 时序：全量完成 + 验证通过 → 一次性输出总结，且总结须逐项对照计划。
    assert "**完成计划项才一次性输出总结（强制）**" in content
    assert "全部落地并验证通过后，才**一次性**输出交付总结" in content
    assert "逐项对照编号计划给出落地位置与证据" in content

    # 未完成 / 未验证时不得出总结，也不得宣称完成，只能给进度与未完成清单。
    assert "**不得输出总结**" in content
    assert "不得使用「已完成 / 全部完成 / 交付完成」等结论性表述" in content
    assert "不得分次拼凑总结" in content
    assert "照常给出变更说明与未完成清单" in content

    # 与分级交付的边界：进度汇报不等于总结。
    assert "分级交付允许中途的**进度汇报**，但进度汇报不构成总结" in content


def test_empty_prompt_incomplete_list_is_long_context_full() -> None:
    """未完成清单按长上下文全量登记，不得只列本轮增量未完成项。"""
    content = builder._load_prompt("prompts_export_main_empty")

    # 术语给出「长上下文」定义：从会话开始到本次回复结束的全部历史。
    assert "**「长上下文」= 从会话开始到本次回复结束的全部历史消息**" in content
    assert "**不得只列本轮增量**" in content

    # 两个清单的未完成项按长上下文累计：旧项不得以「本轮没碰」为由略过。
    assert "**② 的「全量」按长上下文口径**" in content
    assert "**不得只列本轮新增的增量未完成项**" in content
    assert "也不得以「本轮没碰」为由略过旧项" in content
    assert "旧项已在本轮结清的，从清单移除并在①中写明结清位置与证据" in content

    # 计划项承诺、完成标准与示例 14 回引同一口径。
    assert "按〈交付输出〉「两个清单」的长上下文全量口径" in content
    assert "必须在未完成清单中按长上下文全量口径登记" in content
    assert "未完成项按长上下文全量口径汇总" in content
    assert "把此前已登记、至今仍未结清的旧项漏掉" in content


def test_empty_prompt_requires_maintainable_improvable_complete_and_aligned_code() -> None:
    """空模式：新增 / 修改代码必须可维护、可改进、需求对齐且实现完整，禁止降级实现。"""
    content = builder._load_prompt("prompts_export_main_empty")

    # 「可维护性」写成对结构 / 命名 / 复用 / 依赖方向的强制要求，不是口号。
    assert "**可维护性、可改进性、需求对齐与实现完整性（写码要求）**" in content
    assert "职责单一、边界清晰" in content
    assert "复用项目里已有的实现与抽象" in content
    assert "禁止复制粘贴出第二份同类逻辑" in content
    assert "依赖抽象注入而非在内部分支里硬编码具体实现" in content
    assert "注释只解释「为什么」，不复述代码" in content

    # 「可改进性」落到可执行的检查点：沿用既有约定、接口向后可扩展、不过度设计。
    assert "**可改进性**" in content
    assert "沿用既有目录结构、命名与分层约定" in content
    assert "对外接口 / 数据结构保持向后可扩展" in content
    assert "不做投机性过度设计" in content
    assert "明知有问题而本次不改的部分写入交付说明或未完成清单" in content

    # 「需求对齐」：需求逐条落到可核验的实现点，不得替换 / 缩小 / 降级。
    assert "**需求对齐**" in content
    assert "逐条拆成可核验的实现点" in content
    assert "交付前逐条对照给出落地位置与证据" in content
    assert "缺一条即视为未完成" in content
    assert "不得把需求语义替换、缩小或改写成更易实现的近似目标" in content
    assert "不得用「先跑通 / 后续再补 / 下轮再做」替代本次实现" in content
    assert "任何一条被弱化即为**降级实现**，按未完成处理" in content
    assert "禁止自行降低要求" in content

    # 「实现完整性」同样约束每一次新增 / 修改代码，且不得另立标准。
    assert "**实现完整性**" in content
    assert "必须完整覆盖需求与已列计划项" in content
    assert "禁止占位符、stub、TODO、空实现、假数据、mock 冒充" in content
    assert "同一根因下的全部调用方与全部边界" in content
    assert "不得只让示例路径走通、只让报错消失或只让用例变绿" in content
    assert "与本节「实现完整性（红线）」「禁止最小化方案（红线）」同一口径，不另立标准" in content

    # 例外口径收敛：语言 / 框架强制、兼容性硬约束，且必须写明后续改进路径。
    assert "语言 / 框架强制" in content
    assert "兼容性硬约束" in content
    assert "须在交付说明写明原因、影响面与后续改进路径" in content

    # 不得借「可维护性 / 实现完整性」扩大范围。
    assert "**禁止借可维护性 / 实现完整性之名扩大范围**" in content
    assert "不做与当前需求无关的重构" in content
    assert "实现完整性只覆盖本次授权范围内同一根因下的调用方与边界" in content
    assert "按〈授权范围〉申请扩权，未获授权只报告不动手" in content

    # 既有约束不得被新条款顶掉。
    assert "复用优先" in content
    assert "不做无关重构" in content
    assert "禁止最小化方案" in content


def test_empty_prompt_fixes_bottom_layer_when_both_possible() -> None:
    """修 bug 时上层与底层都能修，一律改底层（根因层），不在上层打补丁。"""
    content = builder._load_prompt("prompts_export_main_empty")

    # 条款存在：上层 / 底层定义、强制改底层、禁止上层打补丁。
    assert "**修 bug 的修复层级（强制）**" in content
    assert "**都能**修好同一缺陷" in content
    assert "一律**改底层**" in content
    assert "根因所在层" in content
    assert "禁止在上层打补丁" in content

    # 判定看根因能否一处覆盖，不看改动量大小与改动位置远近。
    assert "不看哪一层改动量更小" in content
    assert "「上层更好改 / 改动更小」不构成改上层的理由" in content

    # 例外收敛为两种，且必须写明理由、影响面、剩余风险与后续路径。
    assert "底层是不可改的外部依赖 / 第三方库" in content
    assert "改底层会破坏既有对外契约" in content
    assert "为何不能改底层、影响面、剩余风险与后续修复路径" in content

    # 改底层的影响面核对与授权边界。
    assert "核对其全部调用方与边界" in content
    assert "按〈授权范围〉申请扩权" in content
    assert "未获授权只报告不动手" in content

    # 与既有红线同向，不得互斥；示例锁定该口径。
    assert "本款是〈工作方式〉「禁止最小化方案（红线）」" in content
    assert "例 21｜上层与底层都能修时改底层" in content
    assert "上层与底层都能修同一缺陷的，按下一款强制改底层" in content


def test_empty_prompt_forbids_bash_python_writing_project_code_files() -> None:
    """空模式：不得用 `bash` / `python` 写项目代码文件（四条硬红线与工具条款同步）。"""
    content = builder._load_prompt("prompts_export_main_empty")

    # 红线第 2 条显式写出禁令本体，并覆盖 bash / python 的常见写文件方式。
    assert "2. **禁止 shell 改写文件**：**不得用 `bash` / `python` 写项目代码文件**" in content
    assert "`cat >` / heredoc 写文件" in content
    assert "`python -c` / `python` 脚本 / `node -e` 写文件" in content
    assert "`git checkout --` 等" in content

    # 回滚例外与日志 / 临时文件例外不得被新禁令顶掉。
    assert "回滚本轮误改是唯一例外（见〈自检与违规回滚〉）" in content
    assert "把命令输出重定向到日志 / 临时文件不受此限" in content

    # 工具条款处同步禁令，避免只在红线一处成立。
    assert "**不得用 `bash` / `python` 写项目代码文件**，不得夹带改写源文件" in content

    # 示例反例同步覆盖 python 脚本写项目代码文件。
    assert "`python` 脚本写项目代码文件" in content


def test_empty_prompt_forbids_cli_blender_use_internal_tool() -> None:
    """空模式：Blender 操作用内部 `blender` 工具，禁止命令行 blender。"""
    content = builder._load_prompt("prompts_export_main_empty")

    # 规则本体：一律用内部 `blender` 工具，禁止 `bash` / `bash_opt` 调命令行 blender。
    assert "**禁止命令行 `blender`（强制）**" in content
    assert "所有 Blender / bpy 场景操作一律用内部 `blender` 工具" in content
    assert "禁止**用 `bash` / `bash_opt` 执行 `blender --background --python ...` 等命令行 Blender 命令" in content
    assert "也禁止通过脚本 / 其他命令间接调用 Blender 可执行文件" in content
    # 红线第 3 条同步该禁令，避免只在工具条款一处成立。
    assert "Blender / bpy 场景操作用 `blender` 工具，禁止用 `bash` 执行 `blender` 命令行" in content
    # 内部工具报错时按报错如实报告，不得退回命令行。
    assert "不得退回命令行" in content


def test_empty_prompt_forces_batched_ops_and_pixel_coordinates() -> None:
    """空模式：`bash_opt` 的 ops 能一起操作强制一起操作；坐标只接受截图像素整数。"""
    content = builder._load_prompt("prompts_export_main_empty")

    # 规则本体：无依赖的多个 op 必须合并进同一次调用的 ops 数组，禁止拆成多次调用。
    assert "**`ops` 能一起操作强制一起操作**" in content
    assert "必须合并进**同一次** `bash_opt` 调用的 `ops` 数组按顺序一次执行" in content
    assert "禁止拆成多次 `bash_opt` 调用逐个 op" in content
    assert "只有后一步的参数必须依据前一步返回的截图 / 结果才能确定" in content

    # 坐标口径：只接受截图像素整数，语义坐标直接报参数非法。
    assert "坐标**只接受截图像素整数**" in content
    assert "禁止使用 `center` / `50%` / `top+1` 等语义坐标" in content
    assert "禁止使用屏幕绝对坐标" in content

    # 例 12 同步：用法例用截图像素坐标，并演示能合并的操作合成同一次 ops。
    assert '"op": "click", "x": 120, "y": 80' in content
    assert '{"op": "type", "text": "q"}' in content
    assert "输入坐标只用截图像素整数" in content
    assert "语义坐标会被拒绝" in content


def test_simple_prompt_forces_batched_ops_and_pixel_coordinates() -> None:
    """简单模式：同样强制 ops 一起操作与截图像素坐标。"""
    content = builder._load_prompt("prompts_export_main_simple")

    assert "**`ops` 能一起操作强制一起操作（红线 · 一票否决）**" in content
    assert "禁止拆成多次 `bash_opt` 调用逐个 op" in content
    assert "禁止 `center` / `50%` / `top+1` 等语义坐标" in content
