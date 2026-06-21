"""
Paths - 项目路径常量

所有模块通过这里获取路径，不要各自用 Path(__file__).parent.parent 推算。

目录结构：
  Capricorn-x/            ← PROJECT_ROOT
  ├── agent/              ← AGENT_DIR
  ├── capabilities/       ← CAPABILITIES_DIR
  ├── config/             ← CONFIG_DIR
  ├── core/               ← CORE_DIR (本文件所在)
  ├── runtime/            ← RUNTIME_DIR（运行态根：trace / 日志 / cron / 通知）
  └── workspace/
"""

from pathlib import Path

CORE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = CORE_DIR.parent

CONFIG_DIR = PROJECT_ROOT / "config"
CAPABILITIES_DIR = PROJECT_ROOT / "capabilities"
RUNTIME_DIR = PROJECT_ROOT / "runtime"
WORKSPACE_DIR = PROJECT_ROOT / "workspace"

# 常用子路径
PROMPTS_DIR = CONFIG_DIR / "prompts"
ROLES_DIR = CONFIG_DIR / "roles"
BUILTIN_EXTENSIONS = CAPABILITIES_DIR / "tools" / "builtin" / "extensions"
WORKFLOW_EXTENSIONS = CAPABILITIES_DIR / "tools" / "workflow" / "extensions"
MEMORY_CONSOLIDATION_DIR = WORKFLOW_EXTENSIONS / "memory_consolidation"

# 垂直领域扩展根目录（v0.4.0）。active vertical 的内容从这里叠加到内置能力之上。
VERTICAL_HUB_DIR = PROJECT_ROOT / "vertical_hub"
