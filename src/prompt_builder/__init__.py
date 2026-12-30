"""提示词构建模块 — 集中管理所有系统提示词的构建逻辑，解决循环依赖

设计说明：
- 各模块的提示词文本存储在项目根目录 prompts/*.md 中
- builder.py 负责从 .md 文件读取并组装完整/子代理系统提示词
- 运行时动态信息（环境、Git）由 env_info.py / vcs_info.py 生成
"""
from .builder import (
    build_environment_info,
    build_execute_agent_system_prompt,
    build_map_agent_system_prompt,
    build_plan_agent_system_prompt,
    build_review_agent_system_prompt,
    build_system_prompt,
    build_subagent_system_prompt,
    reset_prompts_cache,
)
from .env_info import build_work_md
from .hardware_info import (
    detect_cpu,
    detect_disk,
    detect_gpu,
    detect_memory_total,
    detect_screen,
)
from .shell_info import (
    detect_command_line,
    detect_gui_program,
    detect_gui_program_version,
    detect_shell_version,
)
from .vcs_info import check_version_control

__all__ = [
    "build_environment_info",
    "build_work_md",
    "build_execute_agent_system_prompt",
    "build_map_agent_system_prompt",
    "build_plan_agent_system_prompt",
    "build_review_agent_system_prompt",
    "build_system_prompt",
    "build_subagent_system_prompt",
    "check_version_control",
    "detect_command_line",
    "detect_cpu",
    "detect_disk",
    "detect_gpu",
    "detect_memory_total",
    "detect_screen",
    "detect_gui_program",
    "detect_gui_program_version",
    "detect_shell_version",
    "reset_prompts_cache",
]
